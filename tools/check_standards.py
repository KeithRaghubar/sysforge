#!/usr/bin/env python3

# SPDX-FileCopyrightText: 2026 Keith Raghubar
#
# SPDX-License-Identifier: MIT

"""
tools/check_standards.py - pre-release validator for standards compliance.

Guards the mechanically-checkable subset of the committed standards documented
in docs/design/21-standards.md. The behavioural subset (NO_COLOR, --version,
stdout/stderr discipline, RFC 3339 timestamps, reproducibility) is covered by
tests/test_standards_compliance.py instead.

Run before cutting a release. tools/release.sh invokes it from preflight, and
`make check-standards` / `make pre-release` run it locally.

Usage:
    python tools/check_standards.py [--warn] [--check=GROUP] [--list] [--repo=PATH]

Groups:

    paths       XDG/FHS discipline: no source module other than paths.py may
                *construct* a sysforge user dir (Path.home()/expanduser/Path
                with a "...sysforge..." home-relative literal). Docstrings and
                log messages that merely mention a path are not flagged.
    spdx        Every first-party .py under sysforge/ and tools/ carries an
                SPDX-License-Identifier header. If the `reuse` CLI is on PATH,
                the full-tree `reuse lint` is run instead.
    changelog   Every docs/release-notes/v*.md — and the running accumulator
                unreleased.md — has a `#` title and uses only Keep a Changelog
                `##` category headings. In the accumulator only, entries within
                each section must also cite a roadmap ID and ascend by it
                (released notes are immutable history, so they are exempt).
    encoding    UTF-8 discipline: ruff's PLW1514 (preview) reports no text-mode
                open/read_text/write_text without an explicit encoding. Skipped
                with a warning if ruff is not available.
    claude_md   Citation freshness for every CLAUDE.md in the tree: backticked
                path citations must exist and `module.symbol` / `file.py::sym`
                citations must grep-resolve in the cited module. Fail-safe:
                tokens that cannot be mapped to a repo file (class attributes,
                CLI flags, globs, prose) are skipped, never flagged.
    roadmap_ids Cross-checks the three homes of one ID namespace — ROADMAP.md
                (open), docs/ROADMAP-ABANDONED.md (spent), docs/release-notes/
                (shipped): flags an open ID reusing a shipped number, an ID
                listed both as Planned and as Abandoned, an Abandoned heading
                back in ROADMAP.md, a shipped Q-typed ID, and (warn) sequence
                gaps in the active pyproject version's prefix.
    run_seam    External-command execution discipline: subprocess calls use
                argv-list form (never a string command), shell=True carries
                a justified `# noqa: S602` from the single-site allowlist, and
                every spawn passes preexec_fn= so it lifts the controller's
                RLIMIT_AS cap (3.4.0-B11).
    privilege_seam  Escalation discipline: root-escalating argv routes through
                    primitives/privilege.py; raw ["sudo", ...] outside it is an
                    error (probe/drop-priv forms allowlisted).
    local_repo      The sandbox's local repo (STD row 29): no read-write mount
                    literal (`-d`, `--bind=`) — arch-nspawn mounts it read-only —
                    and named only by its home, primitives/local_repo.py.
    deprecations    Deprecation registry discipline (STD row 24): every record in
                    primitives/deprecations.py has a presence proof (a
                    warn_used call site for compat, a resolvable anchor for a
                    shim) and every warn_used literal resolves to a record; a
                    compat surface's removed_in is a major; and nothing declared
                    removed at or before the release target is still present
                    (--target-version). A registry that parses to zero records
                    is an error.
    semver_bump     Declared bump selection (STD row 3): a surface declared
                    removed in the release target must be named by a `## Removed`
                    entry in docs/release-notes/unreleased.md. The bump
                    comparison itself is --require-bump / --derive-bump, used by
                    tools/release.sh preflight, not a group.
    em_dash         User-facing prose (STD row 30): no U+2014 in README.md,
                    docs/guides/, docs/concepts/, the man page source and
                    output, completions,
                    or any non-docstring string literal under sysforge/ (help
                    text, printed messages, generated-file headers). A literal
                    that is only the glyph is allowed. ROADMAP and release
                    notes are exempt (their entry lead is a lint-enforced
                    format).
    design_refs     Every `§Section` reference in docs/design/, both CLAUDE.md
                    files and sysforge/ code names something that exists: a
                    DESIGN.md heading or bold run-in lead (by word-prefix), a
                    design file number or slug, a design .md file, or a
                    standards row (3.5.0-DEV10). External citations (RFC 7231
                    §7.1.3, SemVer §§6–8) are skipped.
    retired_names   No name listed in tools/retired_names.toml (removed flags,
                    tokens, functions) appears in a tracked file outside release
                    notes, ROADMAP, tests, the generated DESIGN.md and each
                    entry's own allow list (3.5.0-DEV12). Whole-word match.
    citations       The claude_md citation check over docs/design/ and the
                    tracked .claude/ agents, skills and rules (3.5.0-DEV15):
                    cited paths, `path/module.symbol`s, .py files and `make`
                    targets exist (a missing target only when it is a near
                    miss of one of ours; the kernel's are quoted on purpose).
                    A bare code name counts only where code uses it, not in a
                    comment, docstring or tests/ string (4.0.0-DEV5).
    design_examples A ```toml block in docs/design/ preceded by
                    `<!-- shipped-example: etc/sysforge/<f>.toml [complete] -->`
                    shows only keys the shipped file has, at its defaults (a
                    `# example` line is exempt); `complete` also requires every
                    shipped key (4.0.0-DEV6).

Drift detection cases (verify these still fire after editing this script):
    - Add `Path.home() / ".cache/sysforge"` to a module other than paths.py.
    - Drop the SPDX header from a sysforge/*.py file.
    - Add a `## Notes` heading to a docs/release-notes/*.md file.
    - Add `open(p, "w")` without encoding= to a sysforge/*.py file.
    - Cite a nonexistent `tools/foo.sh` path in a CLAUDE.md file.
    - Rename a function cited as `module.symbol` in sysforge/CLAUDE.md.
    - Put an em-dash in a log message under sysforge/ or in docs/guides/.
    - Add an ID to ROADMAP Planned that already appears in a shipped v*.md.
    - List the same ID in ROADMAP.md Planned and in docs/ROADMAP-ABANDONED.md.
    - Re-add an `## Abandoned` heading to ROADMAP.md.
    - Reference a Q-typed ID in a shipped release-notes file.
    - Add `subprocess.run("echo hi")` (string form) to a sysforge/*.py file.
    - Add `shell=True` without `# noqa: S602` to a sysforge/*.py file.
    - Add `subprocess.run(["sudo", ...])` (raw escalation) outside privilege.py.
    - Delete a warn_used("…") call site but leave its registry record.
    - Add warn_used("not-registered") to a sysforge/*.py file.
    - Change a compat record's removed_in to a minor (e.g. 3.1.0).
    - Rename the symbol a shim record's anchor cites.
    - Cite `§Toolchain-variant drift detection` (no such heading) in docs/design/.
    - Write a name from tools/retired_names.toml in a comment under sysforge/.
    - Leave a renamed helper's old name in a docstring; cite it in docs/design/.
    - Change a default in etc/sysforge/toolchain.toml but not in 07's example.
    - Cite `make vm-install` (the targets are vm-install-stable/-git) in docs/design/.
    - Replace the _REGISTRY literal with a comprehension (parse finds 0 records).
    - Run with --target-version=3.0.0 while a 3.0.0 removal is still present.
    - Break deprecations.py syntactically and run --check=semver_bump alone
      (a registry parse failure must error there too, not silently pass).
"""

from __future__ import annotations

import argparse
import ast
import inspect
import os
import re
import shutil
import subprocess
import sys
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from _semver_vocab import BUMP_ORDER

REPO = Path(__file__).resolve().parent.parent


@dataclass
class Finding:
    group: str
    severity: str  # "error" or "warn"
    location: str
    message: str


# ===========================================================================
# Group: paths  (XDG / FHS discipline)
# ===========================================================================

# Path *construction* idioms that build a sysforge user dir. These must route
# through the paths.py constants (USER_CONFIG_DIR / USER_CACHE_DIR /
# USER_STATE_DIR). Matching requires the literal "sysforge" so that legitimate
# non-sysforge home paths (e.g. makepkg.conf under ~/.config, Steam config) and
# plain docstring/log mentions of a path are not flagged.
_PATH_CONSTRUCT_RES = (
    re.compile(r"Path\.home\(\)\s*/[^#\n]*sysforge"),
    re.compile(r"""expanduser\(\s*['"]~[^'"]*sysforge"""),
    re.compile(r"""\bPath\(\s*['"]~[^'"]*sysforge"""),
)

# paths.py is the one home allowed to construct these dirs.
_PATHS_EXEMPT = {"sysforge/primitives/paths.py"}


def check_paths(repo: Path) -> list[Finding]:
    findings: list[Finding] = []
    for py in sorted((repo / "sysforge").rglob("*.py")):
        rel = py.relative_to(repo).as_posix()
        if rel in _PATHS_EXEMPT:
            continue
        for lineno, line in enumerate(py.read_text(encoding="utf-8").splitlines(), 1):
            if any(rx.search(line) for rx in _PATH_CONSTRUCT_RES):
                findings.append(Finding(
                    "paths", "error", f"{rel}:{lineno}",
                    "constructs a sysforge user dir directly — import "
                    "USER_CONFIG_DIR/USER_CACHE_DIR/USER_STATE_DIR from paths.py",
                ))
    return findings


# ===========================================================================
# Group: spdx  (REUSE / SPDX licensing)
# ===========================================================================

# The header tag we grep for in the fallback path. Isolated here behind
# REUSE-Ignore guards so `reuse` does not mistake this literal for a license
# declaration *on this file* (the file's real header is at the top).
# REUSE-IgnoreStart
_SPDX_TAG = "SPDX-License-Identifier:"
# REUSE-IgnoreEnd


def check_spdx(repo: Path) -> list[Finding]:
    # Authoritative path: full-tree REUSE compliance when the CLI is available.
    if shutil.which("reuse"):
        proc = subprocess.run(
            ["reuse", "--root", str(repo), "lint"],
            capture_output=True, text=True,
        )
        if proc.returncode != 0:
            return [Finding("spdx", "error", "reuse lint",
                            "tree is not REUSE-compliant (run `reuse lint` for detail)")]
        return []

    # Fallback: require an SPDX license header in every first-party .py source.
    findings: list[Finding] = []
    for base in ("sysforge", "tools"):
        for py in sorted((repo / base).rglob("*.py")):
            rel = py.relative_to(repo).as_posix()
            head = py.read_text(encoding="utf-8")[:512]
            if _SPDX_TAG not in head:
                findings.append(Finding("spdx", "error", rel,
                                        f"missing {_SPDX_TAG} header"))
    return findings


# ===========================================================================
# Group: changelog  (Keep a Changelog)
# ===========================================================================

_KAC_HEADINGS = {"Added", "Changed", "Deprecated", "Removed", "Fixed", "Security"}


def check_changelog(repo: Path) -> list[Finding]:
    findings: list[Finding] = []
    notes_dir = repo / "docs" / "release-notes"
    if not notes_dir.is_dir():
        return findings
    # Lint published notes (v*.md) plus the running accumulator (unreleased.md),
    # since per-task entries are authored in the accumulator all cycle and must
    # obey the same Keep a Changelog vocabulary before they are renamed.
    notes_files = sorted(notes_dir.glob("v*.md"))
    unreleased = notes_dir / "unreleased.md"
    if unreleased.is_file():
        notes_files.append(unreleased)
    for md in notes_files:
        rel = md.relative_to(repo).as_posix()
        text = md.read_text(encoding="utf-8")
        lines = text.splitlines()
        if not any(ln.startswith("# ") for ln in lines):
            findings.append(Finding("changelog", "error", rel,
                                    "missing a `# ` title heading"))
        for lineno, ln in enumerate(lines, 1):
            m = re.match(r"(#+)\s+(.*)", ln)
            if not m:
                continue
            level, heading = len(m.group(1)), m.group(2).strip()
            if level == 1:
                continue  # the `# ` title, validated above
            if heading in _KAC_HEADINGS:
                # Category headings must sit at `## ` exactly. A mis-leveled
                # `### Changed` would otherwise be invisible to this lint and
                # drift in commit-by-commit, defeating incremental authoring.
                if level != 2:
                    findings.append(Finding(
                        "changelog", "error", f"{rel}:{lineno}",
                        f"`{'#' * level} {heading}` must be a `## ` "
                        f"Keep a Changelog section heading",
                    ))
            elif level == 2:
                findings.append(Finding(
                    "changelog", "error", f"{rel}:{lineno}",
                    f"`## {heading}` is not a Keep a Changelog category "
                    f"({', '.join(sorted(_KAC_HEADINGS))})",
                ))
    if unreleased.is_file():
        findings.extend(_check_accumulator_id_order(repo, unreleased))
    return findings


def _entry_sort_key(block: str) -> tuple[int, int, int, str, int, int] | None:
    """Ascending-order key for one accumulator entry: its first roadmap ID.

    The *first* ID is the entry's filing ID — later ones are cross-references
    (a related item, the item a fix regressed). `promoted from <ID>` names the
    old pre-promotion ID and is stripped for the same reason
    :func:`shipped_ids_from_text` strips it.

    The trailing element is the `(n/N)` facet number of a repeated ID (0 when
    absent). Two entries filed under the same ID otherwise compare *equal*,
    which would leave their relative order the one spot in the accumulator no
    lint constrains; the facet makes `(1/2)` sort before `(2/2)`.
    """
    body = _HTML_COMMENT_RE.sub("", block)
    body = re.sub(r"promoted from\s+`?" + _ID_RE.pattern, "", body)
    m = _ID_RE.search(body)
    if not m:
        return None
    ver, typ, num = _parse_id(m.group(0))  # type: ignore[misc]
    major, minor, patch = (int(p) for p in ver.split("."))
    lead = _RN_ENTRY_RE.match(block)
    facet = int(lead.group(2)) if lead and lead.group(2) else 0
    return (major, minor, patch, typ, num, facet)


# An accumulator entry's lead: `- **`<ID>` — <title>.** <body>`, the same shape
# ROADMAP.md entries use (gen_roadmap_table._ENTRY_RE), so an item reads
# identically on the backlog and in the notes. Leading with the ID also makes
# `_entry_sort_key`'s "first ID is the filing ID" structural rather than a
# convention about where in the prose the ID happened to be dropped.
#
# One item routinely ships several distinct user-visible changes, so its ID
# repeats across entries. A repeat within one section carries a `(n/N)` facet
# suffix — `- **`<ID>` (n/N) — <title>.**` — so the entry states up front that
# it is one facet of a larger item rather than reading as a duplicate filing.
# Cross-section repeats carry none: one Keep a Changelog entry cannot span
# `Changed` and `Removed`, and a `(2/3)` under a heading the reader arrives at
# with no memory of `(1/3)` explains nothing.
_RN_ENTRY_RE = re.compile(
    r"^- \*\*`(\d+\.\d+\.\d+-[A-Z]+\d+)`(?:\s+\((\d+)/(\d+)\))?\s*—\s")


_BEFORE_LABEL = "**Before:**"
_NOW_LABEL = "**Now:**"
#: A label anywhere but at the start of its own nested bullet.
_INLINE_LABEL_RE = re.compile(r"(?<!^  - )\*\*(?:Before|Now):\*\*")


def _check_before_now(lines: list[str], cur_id: str, typ: str, where: str) -> list[Finding]:
    """An entry's body labels which behaviour each part describes.

    A title states the behaviour after the change; the body says what it was
    under `**Before:**` and what it is under `**Now:**`, so a reader never has
    to work out from tense alone whether a sentence describes the defect or
    the fix (an entry that copied its ROADMAP title described the bug in the
    title and the fix in the body). Every entry has a `**Now:**`; a `B` entry
    also has a `**Before:**`, since a fix always replaces a behaviour, and it
    comes first. Other types add `**Before:**` when they replace something.
    Each part is its own nested bullet: run together in one paragraph, the two
    are hard to tell apart (4.2.0-DEV5).
    """
    findings: list[Finding] = []
    text = "\n".join(lines)
    now = text.find(_NOW_LABEL)
    before = text.find(_BEFORE_LABEL)
    if now < 0:
        findings.append(Finding(
            "changelog", "error", where,
            f"`{cur_id}` has no `{_NOW_LABEL}` part: say what the behaviour "
            f"is after the change (and under `{_BEFORE_LABEL}` what it was)",
        ))
    if typ == "B" and before < 0:
        findings.append(Finding(
            "changelog", "error", where,
            f"`{cur_id}` is a fix with no `{_BEFORE_LABEL}` part: say what "
            "the defective behaviour was, then under "
            f"`{_NOW_LABEL}` what it is now",
        ))
    if before >= 0 and now >= 0 and before > now:
        findings.append(Finding(
            "changelog", "error", where,
            f"`{cur_id}`: `{_BEFORE_LABEL}` must come before `{_NOW_LABEL}`",
        ))
    if any(_INLINE_LABEL_RE.search(line) for line in lines):
        findings.append(Finding(
            "changelog", "error", where,
            f"`{cur_id}`: put `{_BEFORE_LABEL}` and `{_NOW_LABEL}` each on its own "
            f"line, as a bullet under the title (`  - {_NOW_LABEL} …`)",
        ))
    return findings


def _check_accumulator_id_order(repo: Path, unreleased: Path) -> list[Finding]:
    """Entries within each `## ` section must lead with their ID and ascend by it.

    Scoped to the accumulator only, on the same reasoning as the `roadmap_ids`
    Q-promotion check: released `v*.md` files are immutable history and are
    grandfathered. The accumulator is the only file still being appended to,
    and it is the one the ordering rule exists for — CLAUDE.md requires a
    re-sort on every add/remove precisely so concurrent entries land
    deterministically instead of accreting in landing order.

    Ordering is (version, type, number), so within a cycle `B` precedes `DEV`
    precedes `DOC` precedes `F` precedes `Q` precedes `STD`. An entry with no
    ID is reported rather than silently sorted last: every entry is required
    to cite its roadmap ID. A `DOC`- or `DEV`-filed entry must sit under
    `## Changed` (3.3.0-STD1, 3.4.0-STD1): neither changes an API, so neither
    may imply more than a patch bump.
    """
    findings: list[Finding] = []
    rel = unreleased.relative_to(repo).as_posix()
    heading: str | None = None
    blocks: list[tuple[int, list[str]]] = []

    def flush() -> None:
        if heading is None:
            return
        # Pass 1: parse. The facet suffix is validated against how often its ID
        # occurs in *this* section, so nothing can be checked until every entry
        # under the heading has been seen.
        parsed: list[tuple[int, str, tuple[int, int, int, str, int, int],
                           re.Match[str] | None]] = []
        for lineno, block in blocks:
            text = "".join(block)
            key = _entry_sort_key(text)
            if key is None:
                findings.append(Finding(
                    "changelog", "error", f"{rel}:{lineno}",
                    f"entry under `## {heading}` cites no roadmap ID "
                    f"(every entry records the item it shipped)",
                ))
                continue
            lead = _RN_ENTRY_RE.match(block[0])
            if lead is None:
                findings.append(Finding(
                    "changelog", "error", f"{rel}:{lineno}",
                    f"entry under `## {heading}` must lead with its roadmap ID: "
                    "``- **`<ID>` — <title>.** <body>``, the same shape "
                    "ROADMAP.md entries use",
                ))
            cur_id = f"{key[0]}.{key[1]}.{key[2]}-{key[3]}{key[4]}"
            findings.extend(_check_before_now(block, cur_id, key[3],
                                              f"{rel}:{lineno}"))
            if key[3] == "DOC" and heading != "Changed":
                findings.append(Finding(
                    "changelog", "error", f"{rel}:{lineno}",
                    f"`{cur_id}` is a DOC entry under `## {heading}` — "
                    "user-facing doc changes file under `## Changed` only "
                    "(the section drives the derived SemVer bump, and docs "
                    "change no API)",
                ))
            if key[3] == "DEV" and heading != "Changed":
                findings.append(Finding(
                    "changelog", "error", f"{rel}:{lineno}",
                    f"`{cur_id}` is a DEV entry under `## {heading}` — "
                    "contributor-only work (tests, tools, Makefile) files under "
                    "`## Changed` only (the section drives the derived SemVer "
                    "bump, and it changes no API)",
                ))
            parsed.append((lineno, cur_id, key, lead))

        counts = Counter(cur_id for _, cur_id, _, _ in parsed)
        seen: dict[str, set[int]] = {}
        prev_key = None
        prev_label = None
        for lineno, cur_id, key, lead in parsed:
            total = counts[cur_id]
            facet = key[5]
            if total == 1 and facet:
                findings.append(Finding(
                    "changelog", "error", f"{rel}:{lineno}",
                    f"`{cur_id}` appears once under `## {heading}` — drop the "
                    f"`(n/N)` suffix (a lone entry is not one facet of several)",
                ))
            elif total > 1 and not facet:
                findings.append(Finding(
                    "changelog", "error", f"{rel}:{lineno}",
                    f"`{cur_id}` repeats {total} times under `## {heading}` — "
                    f"suffix each entry's ID `(n/{total})` so it reads as one "
                    f"facet, not a duplicate filing",
                ))
            elif total > 1 and lead is not None and int(lead.group(3)) != total:
                findings.append(Finding(
                    "changelog", "error", f"{rel}:{lineno}",
                    f"`{cur_id}` denominator is `/{lead.group(3)}` but it has "
                    f"{total} entries under `## {heading}` — restate as "
                    f"`(n/{total})`",
                ))
            if total > 1 and facet:
                bucket = seen.setdefault(cur_id, set())
                if facet in bucket or not 1 <= facet <= total:
                    findings.append(Finding(
                        "changelog", "error", f"{rel}:{lineno}",
                        f"`{cur_id}` facets must number 1..{total} once each "
                        f"under `## {heading}` — `({facet}/…)` is duplicated "
                        f"or out of range",
                    ))
                bucket.add(facet)
            label = f"{cur_id} ({facet}/{total})" if facet else cur_id
            if prev_key is not None and key < prev_key:
                findings.append(Finding(
                    "changelog", "error", f"{rel}:{lineno}",
                    f"`## {heading}` entries must ascend by roadmap ID: "
                    f"{label} follows {prev_label} — re-sort the section "
                    f"(CLAUDE.md: re-sort on every add/remove)",
                ))
            prev_key, prev_label = key, label

    for lineno, ln in enumerate(unreleased.read_text(encoding="utf-8").splitlines(),
                                1):
        if ln.startswith("## "):
            flush()
            heading, blocks = ln[3:].strip(), []
        elif heading is None:
            continue
        elif ln.startswith("- "):
            blocks.append((lineno, [ln]))
        elif blocks:
            blocks[-1][1].append(ln)
    flush()
    return findings


# ===========================================================================
# Group: encoding  (UTF-8 discipline via ruff PLW1514)
# ===========================================================================

def check_encoding(repo: Path) -> list[Finding]:
    if not shutil.which("ruff"):
        return [Finding("encoding", "warn", "ruff",
                        "ruff not found — skipping PLW1514 encoding check")]
    proc = subprocess.run(
        ["ruff", "check", "sysforge", "tools",
         "--select", "PLW1514", "--preview", "--output-format", "concise"],
        cwd=repo, capture_output=True, text=True,
    )
    findings: list[Finding] = []
    for line in proc.stdout.splitlines():
        if "PLW1514" in line:
            loc = line.split(":", 1)[0] if ":" in line else "?"
            findings.append(Finding("encoding", "error", loc,
                                    "text-mode I/O without explicit encoding= (UTF-8)"))
    return findings


# ===========================================================================
# Group: claude_md  (CLAUDE.md citation freshness)
# ===========================================================================

# Backticked tokens in CLAUDE.md files. A token is only *flagged* when it maps
# unambiguously to a repo file that is missing, or to a module that no longer
# contains the cited symbol. Anything ambiguous is skipped — the lint must
# never force prose rewrites to appease a false positive.
_BACKTICK_RE = re.compile(r"`([^`]+)`")

# Directory trees to ignore when discovering CLAUDE.md files.
_CLAUDE_MD_SKIP_DIRS = {".git", ".venv", "node_modules", "__pycache__"}

# Bare-token first segments that are stdlib/external, never sysforge modules.
_EXTERNAL_MODULES = {"os", "sys", "re", "json", "pathlib", "subprocess", "shutil"}

# Characters that mark a token as prose/pattern rather than a checkable
# citation (globs, env reads, placeholders, shell fragments, ellipses).
_UNCHECKABLE_RE = re.compile(r"[\s*<>\[\]{}$~@=|,'\"§…]")

_PATHLIKE_RE = re.compile(r"^[\w./-]+$")
_DOTTED_RE = re.compile(r"^[A-Za-z_][\w.]*$")


_FILES_BY_NAME: dict[str, dict[str, list[Path]]] = {}


def _files_named(repo: Path, name: str) -> list[Path]:
    """Every file called ``name`` in the tree, outside the skipped dirs.

    One walk per repo, cached, pruning ``.venv`` and the like instead of
    descending into them: a ``rglob`` per citation walked the whole tree about
    900 times a run and was most of the citation check's time.
    """
    key = str(repo)
    if key not in _FILES_BY_NAME:
        index: dict[str, list[Path]] = {}
        for root, dirs, files in os.walk(repo):
            dirs[:] = sorted(d for d in dirs if d not in _CLAUDE_MD_SKIP_DIRS)
            for f in files:
                index.setdefault(f, []).append(Path(root) / f)
        _FILES_BY_NAME[key] = index
    return _FILES_BY_NAME[key].get(name, [])


def _resolve_module_file(repo: Path, name: str) -> Path | None:
    """Locate `<name>.py` in the tree; None if absent or ambiguous."""
    hits = _files_named(repo, f"{name}.py")
    return hits[0] if len(hits) == 1 else None


# Things cited on purpose after their removal, in a passage about that history.
_CITATION_HISTORY = {"doctor.flat_flags", "_DOCTOR_MIGRATION", "_prompt_llvm_recovery",
                     "from_fix_suggestion", "from_toolchain_check",
                     # Named as what a change replaced ("the old …", "was …").
                     "_check_pkgver_consistency", "suspend_for_prompt",
                     "patch_hotplug_fragment_merge", "_print_report", "base_install"}
# Names from other software the docs quote: pacman, LLVM, systemd-boot, sysctl,
# makechrootpkg, and PKGBUILD example variables.
_CITATION_EXTERNAL = {"IgnorePkg", "InitializeAllTargets", "LoaderEntryDefault",
                      "kptr_restrict", "unprivileged_bpf_disabled", "install_packages",
                      "depends_x86_64", "sha256sums_x86_64", "package_bar", "_pkgver",
                      # Listed since 4.0.0-DEV5: they had passed only because a
                      # code comment quoted them too.
                      "DownloadUser", "DatabaseOptional", "LocalFileSigLevel",  # pacman.conf
                      "secure_path", "passwd_timeout", "timestamp_timeout",  # sudoers
                      "package_mesa", "package_foo", "source_x86_64", "_pydeps",  # PKGBUILDs
                      "_pick", "check_root",  # mesa's PKGBUILD helper; devtools
                      "alpm_pkg_vercmp", "sd_journal_send",  # libalpm; libsystemd
                      "wp_linux_drm_syncobj_v1",  # Wayland protocol
                      "llvm_check_source_file_list", "llvm_setup_rpath"}  # LLVM CMake
# A bare code name: `_private`, `snake_case_name`, `CamelCase` (3.5.0-DEV15).
_CODE_NAME_RE = re.compile(
    r"^(?:_[A-Za-z0-9_]+|[a-z][a-z0-9]*(?:_[a-z0-9]+)+|[A-Z][a-z0-9]+(?:[A-Z][a-z0-9]+)+)$")
_CODE_WORDS: dict[str, "_WordIndex"] = {}


_WORD_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def _py_words(text: str, *, strings: bool) -> set[str]:
    """Identifiers a Python file really uses, minus comments and docstrings.

    A renamed helper's old name survives in prose, a comment or a docstring
    that was not updated with it, and that prose kept stale design citations
    passing (4.0.0-DEV5). String literals count when ``strings`` (a config key
    lives in the code only as ``"reuse_unchanged"``), but not in ``tests/``,
    whose strings are as often fixture code as real names.
    """
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return set(_WORD_RE.findall(text))
    docs = {id(n.value) for n in ast.walk(tree)
            if isinstance(n, ast.Expr) and isinstance(n.value, ast.Constant)
            and isinstance(n.value.value, str)}
    words: set[str] = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Name):
            words.add(n.id)
        elif isinstance(n, ast.Attribute):
            words.add(n.attr)
        elif isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            words.add(n.name)
        elif isinstance(n, (ast.arg, ast.keyword)) and n.arg:
            words.add(n.arg)
        elif isinstance(n, ast.alias):
            words |= set(_WORD_RE.findall(f"{n.name} {n.asname or ''}"))
        elif isinstance(n, ast.ImportFrom) and n.module:
            words |= set(_WORD_RE.findall(n.module))
        elif isinstance(n, (ast.Global, ast.Nonlocal)):
            words |= set(n.names)
        elif (strings and isinstance(n, ast.Constant) and isinstance(n.value, str)
              and id(n) not in docs):
            words |= set(_WORD_RE.findall(n.value))
    return words


class _WordIndex:
    """Per-file word sets for the bare-name check, with Python files verified lazily.

    Every file's raw words are collected up front (cheap); a ``.py`` file is
    parsed by :func:`_py_words` only when it is a candidate for a name being
    looked up, and the result is cached. Parsing all of them up front cost
    about 6s a run; most names resolve in the first file that holds them.
    """

    def __init__(self, repo: Path) -> None:
        self.files: list[tuple[str, str, set[str]]] = []
        self._parsed: dict[str, set[str]] = {}
        for path in _tracked_text_files(repo):
            rel = path.relative_to(repo).as_posix()
            if rel.startswith(("docs/", ".claude/")) or rel.endswith(".md"):
                continue
            try:
                text = path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            self.files.append((rel, text, set(_WORD_RE.findall(text))))
        # Cheapest proof first: a non-Python file needs no parse, and a name
        # the code defines is found in sysforge/ before a test that uses it.
        self.files.sort(key=lambda f: (f[0].endswith(".py"), f[0].startswith("tests/")))

    def has(self, name: str) -> bool:
        """True when code uses ``name``: any non-Python file holding it, or a
        Python file where :func:`_py_words` keeps it."""
        for rel, text, words in self.files:
            if name not in words:
                continue
            if not rel.endswith(".py"):
                return True
            if rel not in self._parsed:
                self._parsed[rel] = _py_words(text, strings=not rel.startswith("tests/"))
            if name in self._parsed[rel]:
                return True
        return False


def _code_has(repo: Path, name: str) -> bool:
    """Whether the repo's tracked non-doc files use ``name`` (see _WordIndex).

    Python files count only what :func:`_py_words` keeps; other files (TOML,
    shell, completions, the Makefile) every word, since a shipped config key
    is often only there, commented out as its default.
    """
    key = str(repo)
    if key not in _CODE_WORDS:
        _CODE_WORDS[key] = _WordIndex(repo)
    return _CODE_WORDS[key].has(name)


# The repo's own top-level and package directories: a path into one of these is
# a citation even if that whole directory is gone.
_REPO_TOP_DIRS = {"tools", "tests", "docs", "sysforge", "etc", "completions", "man",
                  "primitives", "pipeline", "verbs", "build", "ui"}
# Local variables the design prose names attributes of: `run.plan` is update's
# UpdateRun record, not primitives/run.py.
_CITATION_LOCALS = {"run", "self", "args", "options", "opts", "state", "registry"}
# A version or name placeholder (`docs/release-notes/vX.Y.Z.md`).
_PLACEHOLDER_RE = re.compile(r"X\.Y|\bvX\b|\bNN\b|\bNAME\b")
# `primitives/config.py:91`, `build_core.py:268-270`: a file of ours plus a line.
_LINE_CITATION_RE = re.compile(r"([\w/.-]+\.(?:py|sh|toml|md)):\d+(?:-\d+)?")


def _make_targets(repo: Path) -> set[str]:
    mk = repo / "Makefile"
    if not mk.is_file():
        return set()
    return set(re.findall(r"^([A-Za-z0-9_.-]+)\s*:(?!=)", mk.read_text(encoding="utf-8"),
                          re.MULTILINE))


def _git_ignored(repo: Path, rel: str) -> bool:
    """A gitignored path is generated: it exists after a build, never in a clean
    checkout, so whether it exists here depends on the machine."""
    r = subprocess.run(["git", "-C", str(repo), "check-ignore", "-q", "--no-index", rel],
                       capture_output=True)
    return r.returncode == 0


def _check_citation(repo: Path, token: str) -> str | None:
    """Return an error message for a stale citation, or None (ok/skipped)."""
    # `make <target> ...` (3.5.0-DEV15): the target must exist.
    if token.startswith("make ") and len(token.split()) >= 2:
        target = token.split()[1]
        if re.fullmatch(r"[a-z][\w-]*", target) and "=" not in target:
            import difflib
            targets = _make_targets(repo)
            # Only a near miss of one of ours is stale; `make nconfig` and
            # `make htmldocs` are the kernel's targets, quoted on purpose.
            near = ([t for t in sorted(targets) if t.startswith(target + "-")]
                    or difflib.get_close_matches(target, sorted(targets), n=1, cutoff=0.85))
            if targets and target not in targets and near:
                return (f"cites `{token}` but the Makefile has no `{target}` target "
                        f"(did it become `{near[0]}`?)")
        return None
    if token in _CITATION_HISTORY or _PLACEHOLDER_RE.search(token):
        return None
    # `config.py:91` (4.0.0-DEV9): a line number moves on every edit above it,
    # and only the path was ever resolved, so both in the design had gone stale.
    if m := _LINE_CITATION_RE.fullmatch(token):
        return (f"cites a line number (`{token}`); cite `{m.group(1)}::<symbol>` "
                "instead, which this check resolves")
    if token.split(".")[0] in _CITATION_LOCALS and "/" not in token:
        return None
    # A bare code name with no module to resolve it against: it must at least
    # exist somewhere in the code (`_confirm_or_abort` had been gone for years).
    bare = token.split("(", 1)[0]
    if _CODE_NAME_RE.match(bare) and bare not in _CITATION_EXTERNAL:
        if not _code_has(repo, bare):
            return f"cites `{bare}`, which nothing in the code defines or uses"
        return None
    # `file.py::symbol` — resolve the file, then grep for the symbol.
    if "::" in token:
        file_part, _, sym = token.partition("::")
        mod = _resolve_module_file(repo, file_part.removesuffix(".py")) \
            if file_part.endswith(".py") else None
        if mod is None or not sym.isidentifier():
            return None
        if sym not in mod.read_text(encoding="utf-8"):
            return f"cites `{token}` but {mod.relative_to(repo)} has no `{sym}`"
        return None

    # Call syntax: keep only the callee (`pacman.get_pkgdest()` etc.).
    token = token.split("(", 1)[0]
    if not token or _UNCHECKABLE_RE.search(token) or token.startswith(("/", "-", ".")):
        return None

    # Explicit relative path (contains `/`): must exist, repo- or sysforge-
    # relative (the fragment cites `primitives/paths.py` style paths).
    if "/" in token:
        if not _PATHLIKE_RE.match(token):
            return None
        rel = token.rstrip("/")
        if (repo / rel).exists() or (repo / "sysforge" / rel).exists():
            return None
        # Only a path into this repo can be stale; `root/usr/bin`, `and/or` and
        # runtime paths start with a segment the repo does not have.
        first = rel.split("/")[0]
        if first not in _REPO_TOP_DIRS and not (
                (repo / first).exists() or (repo / "sysforge" / first).exists()):
            return None
        # `etc/pam.d`, `etc/sudoers.d`: system paths; the repo's etc/ holds
        # only what it ships.
        parts = rel.split("/")
        if first == "etc" and len(parts) > 1 and not (repo / "etc" / parts[1]).exists():
            return None
        if rel.startswith("sysforge/_data"):
            return None  # exists only in the built wheel (force-include)
        if _git_ignored(repo, rel):
            return None  # a generated intermediate (`man/sysforge.1.scd`)
        # `primitives/artifacts.unified_rows`: a module path, then a symbol.
        head, _, tail = rel.rpartition("/")
        modname, dot, sym = tail.partition(".")
        if not dot and any((b / head / f"{tail}.py").is_file() for b in (repo, repo / "sysforge")):
            return None  # `primitives/install_reconcile`: a module named without .py
        if dot and sym and Path(tail).suffix not in (".py", ".md", ".sh", ".toml", ".json"):
            for base in (repo, repo / "sysforge"):
                mod = base / head / f"{modname}.py"
                if mod.is_file():
                    if sym.split(".")[0] not in mod.read_text(encoding="utf-8"):
                        return (f"cites `{token}` but {mod.relative_to(repo)} has no "
                                f"`{sym.split('.')[0]}`")
                    return None
        return f"cites path `{token}` which does not exist"

    # Bare script/module filename: resolvable anywhere in the tree.
    if token.endswith(".sh"):
        return None  # a bare script name is as often the kernel's or the user's
    if token.endswith(".py"):
        if (repo / token).exists() or _files_named(repo, token):
            return None
        return f"cites `{token}` — no such file in the tree"

    # Dotted `module[.module...].symbol` seam citation.
    if "." in token and _DOTTED_RE.match(token) and not token.endswith("."):
        segs = token.split(".")
        first = segs[0]
        # Skip stdlib, CamelCase class attrs, and 1-char tails (`build_core.X`).
        if first in _EXTERNAL_MODULES or not first.islower() or len(segs[-1]) < 2:
            return None
        # Literal file in the repo root (`sysforge.install`, `foo.toml`)?
        if (repo / token).exists():
            return None
        # Walk leading segments as packages: `verbs.runner.run_verb` →
        # sysforge/verbs/runner.py :: run_verb. Longest module prefix wins.
        mod: Path | None = None
        sym_segs: list[str] = []
        for i in range(len(segs) - 1, 0, -1):
            candidate = "/".join(segs[:i]) + ".py"
            for base in (repo, repo / "sysforge", repo / "sysforge" / "primitives"):
                if (base / candidate).is_file():
                    mod, sym_segs = base / candidate, segs[i:]
                    break
            if mod:
                break
        if mod is None:
            mod = _resolve_module_file(repo, first)
            sym_segs = segs[1:]
        if mod is None:
            return None  # can't map — skip, fail-safe
        if sym_segs and sym_segs[0] not in mod.read_text(encoding="utf-8"):
            # Several modules share a name (the kernel stage's config.py beside
            # primitives/config.py): any of them defining it will do.
            same = _files_named(repo, f"{segs[0]}.py")
            if any(sym_segs[0] in p.read_text(encoding="utf-8") for p in same):
                return None
            return (f"cites `{token}` but {mod.relative_to(repo)} "
                    f"has no `{sym_segs[0]}`")
    return None


def check_claude_md(repo: Path) -> list[Finding]:
    findings: list[Finding] = []
    for md in sorted(repo.rglob("CLAUDE.md")):
        if _CLAUDE_MD_SKIP_DIRS & set(md.parts):
            continue
        rel = md.relative_to(repo).as_posix()
        seen: set[str] = set()
        for token in _inline_code(md.read_text(encoding="utf-8")):
            token = token.strip()
            if token in seen:
                continue
            seen.add(token)
            msg = _check_citation(repo, token)
            if msg:
                findings.append(Finding("claude_md", "error", rel, msg))
    return findings



def _inline_code(text: str) -> list[str]:
    """Inline code spans, paired within each line, fenced blocks dropped: a
    ``` fence pairs with the next lone backtick otherwise and shifts every
    span after it, which hid a stale path in a skill file."""
    text = re.sub(r"^\s*```.*?^\s*```", "", text, flags=re.MULTILINE | re.DOTALL)
    return [t for line in text.splitlines() for t in _BACKTICK_RE.findall(line)]


def _citation_findings(repo: Path, files: list[Path], group: str) -> list[Finding]:
    findings: list[Finding] = []
    for md in files:
        rel = md.relative_to(repo).as_posix()
        seen: set[str] = set()
        for token in _inline_code(md.read_text(encoding="utf-8")):
            token = token.strip()
            if token in seen:
                continue
            seen.add(token)
            msg = _check_citation(repo, token)
            if msg:
                findings.append(Finding(group, "error", rel, msg))
    return findings


def check_citations(repo: Path) -> list[Finding]:
    """The CLAUDE.md citation check, over the design docs and the tracked
    `.claude/` agents, skills and rules (3.5.0-DEV15): every cited path, module
    symbol, script and `make` target exists. Those files steer contributors and
    agents as much as CLAUDE.md does, and went stale the same way."""
    files = sorted((repo / "docs/design").rglob("*.md"))
    claude = repo / ".claude"
    if claude.is_dir():
        try:
            out = subprocess.run(["git", "-C", str(repo), "ls-files", "-z", ".claude"],
                                 capture_output=True, check=True).stdout.decode()
            files += sorted(repo / n for n in out.split("\0") if n.endswith(".md"))
        except (OSError, subprocess.CalledProcessError):
            files += sorted(claude.rglob("*.md"))
    return _citation_findings(repo, [f for f in files if f.is_file()], "citations")

# ===========================================================================
# Group: design_examples  (marked TOML examples mirror the shipped config)
# ===========================================================================

# `<!-- shipped-example: etc/sysforge/<file>.toml [complete] -->` on the line
# before a ```toml fence opts the block in (4.0.0-DEV6).
_EXAMPLE_MARKER_RE = re.compile(
    r"<!--\s*shipped-example:\s*(\S+)(\s+complete)?\s*-->\s*\n```toml\n(.*?)\n```",
    re.DOTALL)
# The line before a ```toml fence names what the block is.
_TOML_FENCE_MARKER_RE = re.compile(r"<!--\s*(?:shipped-example:\s*\S+.*|illustrative)\s*-->")
# A shipped default is a key line commented out with no space after `#`
# (`#reuse_unchanged = false`); prose comments read `# key — what it does`.
_SHIPPED_DEFAULT_RE = re.compile(r"^#([A-Za-z_\[].*)$")
_EXAMPLE_LINE_RE = re.compile(r"^\s*([A-Za-z_][\w-]*)\s*=.*#\s*example\b")


def _flatten(table: dict, prefix: str = "") -> dict[str, object]:
    out: dict[str, object] = {}
    for k, v in table.items():
        key = f"{prefix}{k}"
        if isinstance(v, dict):
            out |= _flatten(v, key + ".")
        else:
            out[key] = v
    return out


def _shipped_defaults(path: Path) -> dict[str, object]:
    """The shipped file's keys, its commented-out defaults uncommented.

    A commented default can span lines (`#packages = [` then `#    "a",`): while
    a bracket it opened is still open, each following `#` line is uncommented
    too, or the array never closes and the whole file fails to parse.
    """
    import tomllib
    lines, depth = [], 0
    for ln in path.read_text(encoding="utf-8").splitlines():
        if depth > 0 and ln.startswith("#"):
            ln = ln[1:]
        elif m := _SHIPPED_DEFAULT_RE.match(ln):
            ln = m.group(1)
        else:
            lines.append(ln)
            continue
        depth += _bracket_balance(ln)
        lines.append(ln)
    return _flatten(tomllib.loads("\n".join(lines)))


def _bracket_balance(line: str) -> int:
    """`[` minus `]` outside quoted strings, up to a comment."""
    balance, quote = 0, ""
    for ch in line:
        if quote:
            quote = "" if ch == quote else quote
        elif ch in "\"'":
            quote = ch
        elif ch == "#":
            break
        elif ch == "[":
            balance += 1
        elif ch == "]":
            balance -= 1
    return balance


def _example_skips(block: str) -> set[str]:
    """Dotted keys whose line says `# example`: the value is illustrative."""
    skips, table = set(), ""
    for ln in block.splitlines():
        if m := re.match(r"^\s*\[\[([^\]]+)\]\](.*)$", ln):
            table = m.group(1).strip() + "."
            if re.search(r"#\s*example\b", m.group(2)):
                skips.add(m.group(1).strip())  # an array of tables flattens to one key
        elif m := re.match(r"^\s*\[([^\]]+)\]", ln):
            table = m.group(1).strip() + "."
        elif m := _EXAMPLE_LINE_RE.match(ln):
            skips.add(table + m.group(1))
    return skips


def check_design_examples(repo: Path) -> list[Finding]:
    """A marked TOML example in docs/design/ mirrors the shipped file, and
    every ```toml block carries a marker (`shipped-example` or `illustrative`,
    4.0.0-DEV9), so leaving one unchecked is a decision, not a default.

    Every key it shows exists in the shipped file with the same default
    (unless its line says `# example`), and a `complete` marker also requires
    every shipped key. The design's toolchain.toml example kept defaults and a
    key set the shipped file had moved past (4.0.0-DEV6); the citation scan
    drops fenced blocks, and check_shipped compares only etc/ with tests/data/.
    """
    import tomllib
    findings: list[Finding] = []
    for md in sorted((repo / "docs/design").rglob("*.md")):
        rel = md.relative_to(repo).as_posix()
        text = md.read_text(encoding="utf-8")
        # Every block opts in or out (4.0.0-DEV9): an unmarked one was never
        # checked, which is how [conflict_groups] outlived its rename.
        for fence in re.finditer(r"^```toml$", text, re.MULTILINE):
            before = text[:fence.start()].rstrip().rsplit("\n", 1)[-1]
            if not _TOML_FENCE_MARKER_RE.search(before):
                findings.append(Finding(
                    "design_examples", "error",
                    f"{rel}:{text.count(chr(10), 0, fence.start()) + 1}",
                    "```toml block has no marker: precede it with `<!-- shipped-example: "
                    "etc/sysforge/<file>.toml -->` if it shows a shipped file, else "
                    "`<!-- illustrative -->`"))
        for m in _EXAMPLE_MARKER_RE.finditer(text):
            target, complete, block = m.group(1), bool(m.group(2)), m.group(3)
            where = f"{rel}:{text.count(chr(10), 0, m.start()) + 1}"
            shipped_path = repo / target
            try:
                shipped = _shipped_defaults(shipped_path)
            except OSError:
                findings.append(Finding("design_examples", "error", where,
                                        f"marks an example of `{target}`, which does not exist"))
                continue
            except tomllib.TOMLDecodeError as e:
                findings.append(Finding("design_examples", "error", where,
                                        f"`{target}`'s defaults do not parse ({e})"))
                continue
            try:
                example = _flatten(tomllib.loads(block))
            except tomllib.TOMLDecodeError as e:
                findings.append(Finding("design_examples", "error", where,
                                        f"example does not parse as TOML ({e})"))
                continue
            skips = _example_skips(block)
            for key, value in example.items():
                if key not in shipped:
                    findings.append(Finding(
                        "design_examples", "error", where,
                        f"example key `{key}` is not in `{target}`"))
                elif key not in skips and shipped[key] != value:
                    findings.append(Finding(
                        "design_examples", "error", where,
                        f"example `{key} = {_toml_repr(value)}` but `{target}` ships "
                        f"{_toml_repr(shipped[key])} (mark the line `# example` "
                        "if the value is illustrative)"))
            if complete:
                for key in sorted(set(shipped) - set(example)):
                    findings.append(Finding(
                        "design_examples", "error", where,
                        f"`{target}` ships `{key}`, which the complete example omits"))
    return findings


def _toml_repr(value: object) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str):
        return f'"{value}"'
    return repr(value)


# ===========================================================================
# Group: roadmap_ids  (ROADMAP.md <-> release-notes ID collision detection)
# ===========================================================================

# ID grammar: <version>-<TYPE><n>, e.g. 2.1.0-F1 -> ("2.1.0", "F", 1).
_ID_RE = re.compile(r"(\d+\.\d+\.\d+)-([A-Z]+)(\d+)")
# A ROADMAP entry: a bullet whose first token is a bold code-span holding an ID.
# Anchoring here skips the `## ID scheme` section's inline prose examples.
_ROADMAP_ENTRY_RE = re.compile(r"^- \*\*`(\d+\.\d+\.\d+-[A-Z]+\d+)`")
# HTML comment blocks carry instructional prose (e.g. the accumulator header's
# "e.g. (1.2.0-F35)") whose IDs are examples, not entries — strip before scan.
_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)


def _parse_id(s: str) -> tuple[str, str, int] | None:
    m = _ID_RE.fullmatch(s)
    if not m:
        return None
    return m.group(1), m.group(2), int(m.group(3))


def roadmap_ids_from_text(text: str, default_state: str = "planned") -> dict[str, str]:
    """Map each bold-bullet ROADMAP entry ID to 'planned' or 'abandoned'.

    ``default_state`` is the state a bullet carries before any state-changing
    heading: 'planned' for `ROADMAP.md`, 'abandoned' for
    `docs/ROADMAP-ABANDONED.md`, whose entries have no `## Abandoned` heading
    above them because the whole file is that section.

    The in-file `^## Abandoned` transition is kept as a fallback so a stray
    section re-added to `ROADMAP.md` still classifies its IDs as spent rather
    than silently returning them to the `next-id` pool. `check_roadmap_ids`
    separately reports that heading as misfiled — losing an ID is the failure
    worth being defensive about, naming the wrong home is the one worth
    reporting.
    """
    state = default_state
    out: dict[str, str] = {}
    for line in text.splitlines():
        if re.match(r"^##\s+Abandoned", line):
            state = "abandoned"
            continue
        if re.match(r"^##\s+", line):
            state = default_state
            continue
        m = _ROADMAP_ENTRY_RE.match(line)
        if m:
            out[m.group(1)] = state
    return out


def shipped_ids_from_text(text: str) -> set[str]:
    """Every ID token in release-notes text, after HTML comments are stripped.

    A `promoted from <ID>` citation records historical lineage — the ID it names
    is the *old* (unshipped) roadmap ID, not a shipped one — so it is stripped
    before token extraction.
    """
    stripped = _HTML_COMMENT_RE.sub("", text)
    stripped = re.sub(r"promoted from\s+`?" + _ID_RE.pattern, "", stripped)
    return {m.group(0) for m in _ID_RE.finditer(stripped)}


def _project_version(repo: Path) -> str:
    pyproject = repo / "pyproject.toml"
    if not pyproject.is_file():
        return ""
    for line in pyproject.read_text(encoding="utf-8").splitlines():
        m = re.match(r'\s*version\s*=\s*"(\d+\.\d+\.\d+)"', line)
        if m:
            return m.group(1)
    return ""


#: The two homes of the roadmap ID namespace, and the state a bare bullet in
#: each one carries. `next_id` must read both: an abandoned ID stays spent, and
#: dropping this file from the walk would reissue exactly the numbers a reader
#: is most likely to look up later.
_ROADMAP_FILES: tuple[tuple[str, str], ...] = (
    ("ROADMAP.md", "planned"),
    ("docs/ROADMAP-ABANDONED.md", "abandoned"),
)


def _gather_ids(repo: Path) -> tuple[dict[str, str], set[str]]:
    roadmap: dict[str, str] = {}
    for rel, default_state in _ROADMAP_FILES:
        md = repo / rel
        if md.is_file():
            roadmap.update(
                roadmap_ids_from_text(md.read_text(encoding="utf-8"), default_state)
            )
    shipped: set[str] = set()
    notes_dir = repo / "docs" / "release-notes"
    if notes_dir.is_dir():
        files = sorted(notes_dir.glob("v*.md"))
        unreleased = notes_dir / "unreleased.md"
        if unreleased.is_file():
            files.append(unreleased)
        for md in files:
            shipped |= shipped_ids_from_text(md.read_text(encoding="utf-8"))
    return roadmap, shipped


def _commit_subject_ids(repo: Path) -> set[str]:
    """IDs cited in HEAD's commit subjects (3.3.0-STD2).

    A `DEV` item shipped before 3.4.0-STD1 filed no release note, so its
    squash-commit subject is its only record. This feeds allocation and the gap check only,
    never the shipped-collision check: a subject that merely *files* an ID
    ("docs: file 3.3.0-F1 …") is not a shipment. Empty outside a git checkout.
    """
    try:
        r = subprocess.run(
            ["git", "-C", str(repo), "log", "--format=%s", "HEAD"],
            capture_output=True, text=True, check=False,
        )
    except OSError:
        return set()
    if r.returncode != 0:
        return set()
    return {m.group(0) for m in _ID_RE.finditer(r.stdout)}


def check_roadmap_ids(repo: Path) -> list[Finding]:
    findings: list[Finding] = []
    roadmap, shipped = _gather_ids(repo)
    planned = {i for i, s in roadmap.items() if s == "planned"}
    abandoned = {i for i, s in roadmap.items() if s == "abandoned"}

    # Check 1: an open (Planned) ID that reuses a shipped number.
    for i in sorted(planned & shipped):
        findings.append(Finding(
            "roadmap_ids", "error", "ROADMAP.md",
            f"{i} is open in ROADMAP but already shipped in release-notes "
            f"(collision — allocate a fresh ID via --next-id)",
        ))
    # Check 2: an ID that is both planned and abandoned. Now a cross-file
    # question (2.5.1-F4 split the sections into two files), and
    # `_gather_ids` merges them into one dict — last file wins — so an ID
    # bulleted in both would vanish from one side of this intersection.
    # Re-scan each file tracking both memberships directly.
    seen_planned: set[str] = set()
    seen_abandoned: set[str] = set()
    for rel, default_state in _ROADMAP_FILES:
        md = repo / rel
        if not md.is_file():
            continue
        for i, s in roadmap_ids_from_text(
            md.read_text(encoding="utf-8"), default_state
        ).items():
            (seen_abandoned if s == "abandoned" else seen_planned).add(i)
    for i in sorted(seen_planned & seen_abandoned):
        findings.append(Finding(
            "roadmap_ids", "error", "ROADMAP.md",
            f"{i} is listed both as Planned and in "
            f"docs/ROADMAP-ABANDONED.md (Abandoned)",
        ))
    # Check 3: the Abandoned section back in ROADMAP.md. Entries there are
    # still counted as spent (roadmap_ids_from_text keeps the transition), so
    # this is a filing error rather than a namespace hazard — but left alone it
    # regrows the section the split removed.
    roadmap_md = repo / "ROADMAP.md"
    if roadmap_md.is_file():
        for n, line in enumerate(
            roadmap_md.read_text(encoding="utf-8").splitlines(), start=1
        ):
            if re.match(r"^##\s+Abandoned", line):
                findings.append(Finding(
                    "roadmap_ids", "error", f"ROADMAP.md:{n}",
                    "abandoned entries live in docs/ROADMAP-ABANDONED.md; "
                    "ROADMAP.md carries forward-looking work only",
                ))
    # Check 4: a Q-typed ID that shipped without promotion to B/DEV/DOC/F/STD. Only the
    # mutable accumulator (unreleased.md) is checked — released v*.md files are
    # immutable history and are grandfathered against past-process Q misses.
    unreleased = repo / "docs" / "release-notes" / "unreleased.md"
    unreleased_ids: set[str] = set()
    if unreleased.is_file():
        unreleased_ids = shipped_ids_from_text(unreleased.read_text(encoding="utf-8"))
    for i in sorted(unreleased_ids):
        parsed = _parse_id(i)
        if parsed and parsed[1] == "Q":
            findings.append(Finding(
                "roadmap_ids", "error", "docs/release-notes/",
                f"{i} is a Q-typed (open-question) ID that appears shipped — "
                f"a Q must be promoted to B/DEV/DOC/F/STD before implementation",
            ))
    # Check 5: sequence gaps, active version prefix only (warn).
    active = _project_version(repo)
    if active:
        by_type: dict[str, set[int]] = {}
        for i in planned | abandoned | shipped | _commit_subject_ids(repo):
            p = _parse_id(i)
            if p and p[0] == active:
                by_type.setdefault(p[1], set()).add(p[2])
        for typ, nums in sorted(by_type.items()):
            for k in range(1, max(nums) + 1):
                if k not in nums:
                    findings.append(Finding(
                        "roadmap_ids", "warn", "ROADMAP.md",
                        f"{active}-{typ}{k} is missing from the {active}-{typ} "
                        f"sequence (gap in the active cycle)",
                    ))
    return findings


def next_id(repo: Path, prefix: str) -> str:
    """Next free ID for a roadmap prefix, across all four sources.

    The sources are ROADMAP.md (planned), docs/ROADMAP-ABANDONED.md (spent —
    an abandoned number is never reissued), docs/release-notes/ (shipped) and
    HEAD's commit subjects (the only record of a `DEV` item shipped before
    3.4.0-STD1, which filed no release note).

    Accepts either a bare ``<TYPE>`` (e.g. ``F``) — the version is derived from
    ``pyproject.toml`` so the caller can't misattribute the cycle, which is the
    whole point of the tool — or a full ``<version>-<TYPE>`` (e.g. ``2.2.0-F``)
    to target a cycle other than the current one.
    """
    if "-" in prefix:
        version, _, typ = prefix.partition("-")
    else:
        version, typ = _project_version(repo), prefix
        if not version:
            raise ValueError(
                "--next-id: could not read the current version from "
                "pyproject.toml; pass an explicit <version>-<TYPE> instead"
            )
    if not re.fullmatch(r"\d+\.\d+\.\d+", version) or not re.fullmatch(r"[A-Z]+", typ):
        raise ValueError(
            f"--next-id expects <TYPE> (e.g. F) or <version>-<TYPE> "
            f"(e.g. 2.2.0-F); got {prefix!r}"
        )
    roadmap, shipped = _gather_ids(repo)
    nums = [
        p[2] for i in (set(roadmap) | shipped | _commit_subject_ids(repo))
        if (p := _parse_id(i)) and p[0] == version and p[1] == typ
    ]
    return f"{version}-{typ}{(max(nums) + 1) if nums else 1}"


# ===========================================================================
# Group: run_seam  (subprocess-seam discipline — STD row 17)
# ===========================================================================

_SUBPROCESS_CALLS = {"run", "Popen", "call", "check_call", "check_output"}
# Allowlist of paths permitted a justified shell=True (each entry also needs
# an inline "noqa: S602" marker at the call site). Empty: no sysforge/ site
# currently uses shell=True — this standard exists to keep it that way. A
# future justified shell=True would add its path here in the same commit.
_RUN_SEAM_SHELL_ALLOWLIST: frozenset[str] = frozenset()


def check_run_seam(repo: Path) -> list[Finding]:
    """External commands: argv-list form only; shell=True needs a justified noqa;
    every spawn passes ``preexec_fn=`` (lifts the controller's RLIMIT_AS)."""
    findings: list[Finding] = []
    for py in sorted((repo / "sysforge").rglob("*.py")):
        rel = py.relative_to(repo).as_posix()
        src = py.read_text(encoding="utf-8")
        try:
            tree = ast.parse(src, filename=rel)
        except SyntaxError:
            continue  # fail-safe: unparseable files are skipped, never flagged
        lines = src.splitlines()
        # Resolve how `subprocess` is imported in THIS file so aliased module
        # imports (`import subprocess as _sp`) and direct function imports
        # (`from subprocess import run`) are covered too — not just the literal
        # `subprocess.run(...)` spelling. Row 17 claims *all* subprocess sites.
        module_aliases: set[str] = set()
        direct_funcs: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == "subprocess":
                        module_aliases.add(alias.asname or "subprocess")
            elif isinstance(node, ast.ImportFrom) and node.module == "subprocess":
                for alias in node.names:
                    if alias.name in _SUBPROCESS_CALLS:
                        direct_funcs.add(alias.asname or alias.name)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            # module-qualified: subprocess.run(...) / _sp.run(...)
            is_seam_call = (
                isinstance(func, ast.Attribute)
                and func.attr in _SUBPROCESS_CALLS
                and isinstance(func.value, ast.Name)
                and func.value.id in module_aliases
            )
            # bare name from `from subprocess import run`
            if not is_seam_call:
                is_seam_call = isinstance(func, ast.Name) and func.id in direct_funcs
            if not is_seam_call:
                continue
            lineno = node.lineno
            # (a) first positional arg must not be a string literal
            if node.args and isinstance(node.args[0], ast.Constant) \
                    and isinstance(node.args[0].value, str):
                findings.append(Finding(
                    "run_seam", "error", f"{rel}:{lineno}",
                    "subprocess call with a string command — use argv-list form "
                    "(STD row 17)",
                ))
            # (c) every spawn lifts the controller's RLIMIT_AS (3.4.0-B11): the
            # 2 GiB cap resource_guard.install() puts on sysforge is inherited by
            # any child that does not undo it — through sudo, into pacman's ALPM
            # hooks (DKMS -> ld.lld OOM). `preexec_fn=lift_for_child` (or
            # make_child_preexec) is the undo; the run/pty seams pass it for
            # their callers, so only raw sites ever need to spell it.
            if not any(kw.arg == "preexec_fn" for kw in node.keywords):
                findings.append(Finding(
                    "run_seam", "error", f"{rel}:{lineno}",
                    "subprocess spawn without preexec_fn= inherits the controller's "
                    "RLIMIT_AS cap — pass resource_guard.lift_for_child (STD row 17)",
                ))
            # (b) shell=True must carry a "noqa: S602" marker and sit in the allowlist
            for kw in node.keywords:
                if kw.arg == "shell" and isinstance(kw.value, ast.Constant) \
                        and kw.value.value is True:
                    # scan the call's source lines for the noqa marker
                    end = getattr(node, "end_lineno", lineno)
                    span = "\n".join(lines[lineno - 1:end])
                    justified = "noqa: S602" in span
                    if not (justified and rel in _RUN_SEAM_SHELL_ALLOWLIST):
                        findings.append(Finding(
                            "run_seam", "error", f"{rel}:{lineno}",
                            "shell=True requires a justified `# noqa: S602` and "
                            "allowlist entry (STD row 17)",
                        ))
    return findings


# ===========================================================================
# Group: privilege_seam  (escalation-seam discipline — STD row 18)
# ===========================================================================

# Structural allowlist of NON-escalation sudo forms (matched on the argv tail
# after the "sudo" head). Anything else must route through privilege.py.
def _is_allowlisted_sudo(elts: list) -> bool:
    """elts: the ast list elements AFTER the leading "sudo" constant."""
    def const(e):
        return e.value if isinstance(e, ast.Constant) else object()
    if not elts:
        return False
    head = const(elts[0])
    if head == "-v":                       # sudo -v  (cred refresh)
        return True
    if head == "-n" and len(elts) >= 2 and const(elts[1]) == "true":
        return True                        # sudo -n true  (probe)
    return head == "-u"                    # sudo -u <any> ...  (drop-privilege)


def _privilege_seam_findings_for_tree(tree: ast.AST, rel: str) -> list[Finding]:
    findings: list[Finding] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.List) or not node.elts:
            continue
        first = node.elts[0]
        if not (isinstance(first, ast.Constant) and first.value == "sudo"):
            continue
        if _is_allowlisted_sudo(node.elts[1:]):
            continue
        findings.append(Finding(
            "privilege_seam", "error", f"{rel}:{node.lineno}",
            "raw sudo escalation — route through primitives/privilege.py "
            "(privileged_argv/run_privileged) (STD row 18)",
        ))
    return findings


def check_privilege_seam(repo: Path) -> list[Finding]:
    """Root-escalating argv must go through primitives/privilege.py."""
    findings: list[Finding] = []
    for py in sorted((repo / "sysforge").rglob("*.py")):
        rel = py.relative_to(repo).as_posix()
        if rel == "sysforge/primitives/privilege.py":
            continue  # the sanctioned home
        src = py.read_text(encoding="utf-8")
        try:
            tree = ast.parse(src, filename=rel)
        except SyntaxError:
            continue  # fail-safe: unparseable files skipped, never flagged
        findings.extend(_privilege_seam_findings_for_tree(tree, rel))
    return findings


# ===========================================================================
# Group: local_repo  (the sandbox's local pacman repo — STD row 29, 3.1.0-F10)
# ===========================================================================

_LOCAL_REPO_HOME = "sysforge/primitives/local_repo.py"
_LOCAL_REPO_NAME = "sysforge-local"


def _string_constants(tree: ast.AST) -> list[tuple[int, str]]:
    return [(n.lineno, n.value) for n in ast.walk(tree)
            if isinstance(n, ast.Constant) and isinstance(n.value, str)]


def check_local_repo(repo: Path) -> list[Finding]:
    """The local repo is never mounted writable and has exactly one home.

    arch-nspawn mounts the repo itself, read-only, from the ``file://`` Server
    in the managed block; sysforge must add no mount of its own, and a ``-d`` or
    ``--bind=`` (read-write) literal would let one malicious build plant a
    package every later sandboxed build installs. Any other module naming the
    repo is a second writer of the chroot's pacman.conf block. First-repo
    ordering is pinned by tests/test_local_repo.py (unit + a real-pacman
    regression), not here.
    """
    findings: list[Finding] = []
    home = repo / _LOCAL_REPO_HOME
    if not home.is_file():
        return [Finding("local_repo", "error", _LOCAL_REPO_HOME,
                        "the local repo's home module is missing")]
    try:
        consts = _string_constants(ast.parse(home.read_text(encoding="utf-8")))
    except SyntaxError:
        return findings  # fail-safe, as elsewhere
    for lineno, value in consts:
        if value == "-d" or value.startswith("--bind="):
            findings.append(Finding(
                "local_repo", "error", f"{_LOCAL_REPO_HOME}:{lineno}",
                "local repo adds a read-write mount; arch-nspawn already mounts "
                "it read-only from the file:// Server"))
    for py in sorted((repo / "sysforge").rglob("*.py")):
        rel = py.relative_to(repo).as_posix()
        if rel == _LOCAL_REPO_HOME:
            continue
        try:
            tree = ast.parse(py.read_text(encoding="utf-8"), filename=rel)
        except SyntaxError:
            continue
        for lineno, value in _string_constants(tree):
            if _LOCAL_REPO_NAME in value:
                findings.append(Finding(
                    "local_repo", "error", f"{rel}:{lineno}",
                    f"names the {_LOCAL_REPO_NAME} repo outside {_LOCAL_REPO_HOME}"))
    return findings


# ===========================================================================
# Group: distro_portability  (Arch-derivative portability — STD row 23)
# ===========================================================================

# The one module permitted to read os-release, and the identity sources that are
# forbidden outright. Distro identity read anywhere else — or inferred from
# pacman.conf, /etc/arch-release or a hostname — is what breaks on an Arch
# derivative, silently and only on someone else's machine.
_OS_RELEASE_HOME = "sysforge/primitives/os_release.py"
_OS_RELEASE_PATHS = ("/etc/os-release", "/usr/lib/os-release")
# Legacy/heuristic identity markers. /etc/arch-release is the classic one: it is
# present on derivatives too, so it identifies nothing.
_FORBIDDEN_IDENTITY_MARKERS = ("/etc/arch-release", "/etc/lsb-release")


def _check_identity_home(repo: Path) -> list[Finding]:
    """Sub-invariant (c): distro identity comes from os-release(5), one primitive."""
    findings: list[Finding] = []
    for py in sorted((repo / "sysforge").rglob("*.py")):
        rel = py.relative_to(repo).as_posix()
        src = py.read_text(encoding="utf-8")
        try:
            tree = ast.parse(src, filename=rel)
        except SyntaxError:
            continue  # fail-safe: unparseable files skipped, never flagged
        for node in ast.walk(tree):
            if not isinstance(node, ast.Constant) or not isinstance(node.value, str):
                continue
            val = node.value
            if val in _OS_RELEASE_PATHS and rel != _OS_RELEASE_HOME:
                findings.append(Finding(
                    "distro_portability", "error", f"{rel}:{node.lineno}",
                    f"os-release read outside {_OS_RELEASE_HOME} — distro "
                    "identity has one home (STD row 23)",
                ))
            elif val in _FORBIDDEN_IDENTITY_MARKERS:
                findings.append(Finding(
                    "distro_portability", "error", f"{rel}:{node.lineno}",
                    f"{val} is not a distro identity (an Arch derivative ships "
                    "it too) — use primitives/os_release.py (STD row 23)",
                ))
    if not (repo / _OS_RELEASE_HOME).is_file():
        findings.append(Finding(
            "distro_portability", "error", _OS_RELEASE_HOME,
            "the os-release home is missing (STD row 23)",
        ))
    return findings


# --- sub-invariant (a): no hardcoded sync-repo names ------------------------
#
# A derivative carries its own sync DBs, often ahead of core/extra, and drops or
# renames others. Any module that decides "is this a repo package?" by comparing
# against a repo-name literal is wrong there — ask pacman instead
# (`aur.repo_packages` runs `pacman -Si`, which is why the repo-vs-AUR makedep
# split in `build_core.prepare_deps` already ports; that split is the failure
# class behind the exit-8 regression documented at build_core.py:268).
#
# The sole allowlisted home is pacman.py's I/O fallback, used only when
# /etc/pacman.conf cannot be read at all.
_REPO_NAMES_HOME = "sysforge/primitives/pacman.py"
_REPO_NAME_LITERALS = frozenset({
    "core", "extra", "multilib", "community", "testing",
    "core-testing", "extra-testing", "multilib-testing",
})


def _check_repo_name_literals(repo: Path) -> list[Finding]:
    """Sub-invariant (a): sync-repo names are read, never hardcoded."""
    findings: list[Finding] = []
    for py in sorted((repo / "sysforge").rglob("*.py")):
        rel = py.relative_to(repo).as_posix()
        if rel == _REPO_NAMES_HOME:
            continue  # the sanctioned fallback
        try:
            tree = ast.parse(py.read_text(encoding="utf-8"), filename=rel)
        except SyntaxError:
            continue  # fail-safe: unparseable files skipped, never flagged
        for node in ast.walk(tree):
            # Only *collection* members and comparison operands: a bare string
            # elsewhere (a kwarg name, a log word) is not a repo-name decision.
            if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
                operands = node.elts
            elif isinstance(node, ast.Compare):
                operands = [node.left, *node.comparators]
            else:
                continue
            for e in operands:
                if isinstance(e, ast.Constant) and e.value in _REPO_NAME_LITERALS:
                    findings.append(Finding(
                        "distro_portability", "error", f"{rel}:{e.lineno}",
                        f"hardcoded sync-repo name {e.value!r} — resolve repos from "
                        "/etc/pacman.conf (pacman._read_sync_repo_names) or ask "
                        "pacman (aur.repo_packages) (STD row 23)",
                    ))
    return findings


# --- sub-invariant (b): the system makepkg.conf is the merge baseline -------
#
# A derivative ships its own -march/LTO defaults in /etc/makepkg.conf. They must
# arrive as the *baseline* that profile keys override, never be replaced by a
# value sysforge invented. Two structural facts keep that true: the path is read
# in exactly one place, and the emitter both loads the system assignments and
# writes them out.
_MAKEPKG_CONF_PATH_HOME = "sysforge/primitives/config.py"
_MAKEPKG_CONF_PATH = "/etc/makepkg.conf"
_MAKEPKG_EMITTER = "sysforge/primitives/makepkg_conf.py"
_MAKEPKG_BASELINE_CALL = "parse_system_makepkg_conf"
_MAKEPKG_BASELINE_VAR = "system_assignments"


def _check_makepkg_baseline(repo: Path) -> list[Finding]:
    """Sub-invariant (b): the system makepkg.conf is read once and merged, not
    replaced."""
    findings: list[Finding] = []

    for py in sorted((repo / "sysforge").rglob("*.py")):
        rel = py.relative_to(repo).as_posix()
        if rel == _MAKEPKG_CONF_PATH_HOME:
            continue  # the sanctioned home (config.SYSTEM_MAKEPKG_CONF)
        try:
            tree = ast.parse(py.read_text(encoding="utf-8"), filename=rel)
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if (isinstance(node, ast.Constant)
                    and node.value == _MAKEPKG_CONF_PATH):
                findings.append(Finding(
                    "distro_portability", "error", f"{rel}:{node.lineno}",
                    f"{_MAKEPKG_CONF_PATH} read outside "
                    f"{_MAKEPKG_CONF_PATH_HOME} — use "
                    "config.SYSTEM_MAKEPKG_CONF / parse_system_makepkg_conf "
                    "(STD row 23)",
                ))

    emitter = repo / _MAKEPKG_EMITTER
    if not emitter.is_file():
        findings.append(Finding(
            "distro_portability", "error", _MAKEPKG_EMITTER,
            "the makepkg.conf emitter is missing (STD row 23)",
        ))
        return findings
    src = emitter.read_text(encoding="utf-8")
    if _MAKEPKG_BASELINE_CALL not in src:
        findings.append(Finding(
            "distro_portability", "error", _MAKEPKG_EMITTER,
            f"emitter no longer calls {_MAKEPKG_BASELINE_CALL}() — the system "
            "conf must be the merge baseline (STD row 23)",
        ))
    # The baseline must be *emitted*, not merely read: the conf is assembled by
    # iterating the system assignments and substituting overrides, so a lost
    # iteration would silently drop every key the derivative set.
    if f"for key, raw_val in {_MAKEPKG_BASELINE_VAR}.items()" not in src:
        findings.append(Finding(
            "distro_portability", "error", _MAKEPKG_EMITTER,
            f"emitter no longer iterates {_MAKEPKG_BASELINE_VAR} when building "
            "conf lines — system conf keys would be dropped from the merged "
            "conf (STD row 23)",
        ))
    return findings


def check_distro_portability(repo: Path) -> list[Finding]:
    """STD row 23 — repo, toolchain-default, and identity assumptions that would
    break an Arch derivative. Three sub-invariants, one group."""
    return (_check_repo_name_literals(repo)
            + _check_makepkg_baseline(repo)
            + _check_identity_home(repo))


# ===========================================================================
# Group: deprecations  (STD row 24 — the deprecation registry)
# ===========================================================================

_DEPRECATIONS_SRC = "sysforge/primitives/deprecations.py"


def _pyproject_version(repo: Path) -> str | None:
    """The current project version, or None if unreadable."""
    pyp = repo / "pyproject.toml"
    if not pyp.exists():
        return None
    m = re.search(r'^version\s*=\s*"([^"]+)"', pyp.read_text(encoding="utf-8"),
                  re.MULTILINE)
    return m.group(1) if m else None


def _ver(s: str) -> tuple[int, int, int]:
    """SemVer X.Y.Z -> comparable tuple. Malformed sorts lowest."""
    m = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)", (s or "").strip())
    return (int(m[1]), int(m[2]), int(m[3])) if m else (0, 0, 0)


_REGISTRY_EMPTY_MSG = (
    "registry parse found no records — the module exists but no "
    "Deprecation(...) literals were readable (built dynamically, "
    "_REGISTRY renamed, or the file has a syntax error?)"
)


def _registry_declared_empty(repo: Path) -> bool:
    """True when deprecations.py parses and assigns ``_REGISTRY`` an empty
    tuple literal: every surface has been retired (3.5.0-F16), which is a
    clean registry, not an unreadable one."""
    src = repo / _DEPRECATIONS_SRC
    try:
        tree = ast.parse(src.read_text(encoding="utf-8"))
    except (OSError, SyntaxError):
        return False
    for node in tree.body:
        target = (node.target if isinstance(node, ast.AnnAssign)
                  else node.targets[0] if isinstance(node, ast.Assign)
                  and len(node.targets) == 1 else None)
        value = getattr(node, "value", None)
        if (isinstance(target, ast.Name) and target.id == "_REGISTRY"
                and isinstance(value, ast.Tuple) and not value.elts):
            return True
    return False


def _parse_registry(repo: Path) -> list[dict]:
    """Statically read the Deprecation(...) records from deprecations.py.

    AST rather than import: this tool honours --repo=PATH, and importing would
    validate the *installed* package while claiming to validate that tree.
    Module-level `NAME = "literal"` assignments are resolved so `kind=CONFIG_KEY`
    yields "config_key".
    """
    src = repo / _DEPRECATIONS_SRC
    if not src.exists():
        return []
    return _parse_registry_source(src.read_text(encoding="utf-8"))


def _parse_registry_source(text: str) -> list[dict]:
    """`_parse_registry` over a source *string*, so a past revision of the file
    (via `git show <sha>:<path>`) parses with the same reader as the working
    tree. Split out for :func:`_historical_registry`, which must answer what a
    record said *after* the commit that deleted it.
    """
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return []
    consts: dict[str, str] = {}
    for node in tree.body:
        if (isinstance(node, ast.Assign) and len(node.targets) == 1
                and isinstance(node.targets[0], ast.Name)
                and isinstance(node.value, ast.Constant)
                and isinstance(node.value.value, str)):
            consts[node.targets[0].id] = node.value.value
    records: list[dict] = []
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                and node.func.id == "Deprecation"):
            continue
        rec: dict = {}
        for kw in node.keywords:
            if isinstance(kw.value, ast.Constant):
                rec[kw.arg] = kw.value.value
            elif isinstance(kw.value, ast.Name):
                rec[kw.arg] = consts.get(kw.value.id)
        records.append(rec)
    return records


def _warn_used_surfaces(repo: Path) -> dict[str, list[str]]:
    """Map surface -> call-site paths for every `warn_used("…")` in sysforge/."""
    out: dict[str, list[str]] = {}
    for py in sorted((repo / "sysforge").rglob("*.py")):
        try:
            tree = ast.parse(py.read_text(encoding="utf-8"))
        except SyntaxError:
            continue
        rel = py.relative_to(repo).as_posix()
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            fn = node.func
            name = (fn.attr if isinstance(fn, ast.Attribute)
                    else fn.id if isinstance(fn, ast.Name) else None)
            if name != "warn_used" or not node.args:
                continue
            arg = node.args[0]
            if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                out.setdefault(arg.value, []).append(rel)
    return out


def _anchor_error(repo: Path, anchor: str) -> str | None:
    """Presence probe for a SHIM record's anchor: `<repo-relative>.py::<symbol>`.

    Deliberately NOT _check_citation: that helper fail-safes to None whenever
    _resolve_module_file cannot uniquely resolve a name, which for a presence
    probe inverts the result — an unresolvable anchor would silently pass. Here
    an unresolvable anchor is an error.
    """
    file_part, sep, sym = anchor.partition("::")
    if not sep or not sym.isidentifier() or not file_part.endswith(".py"):
        return f"anchor {anchor!r} is not `<repo-relative path>.py::<symbol>`"
    p = repo / file_part
    if not p.exists():
        return f"anchor {anchor!r}: {file_part} does not exist"
    if not re.search(rf"\b{re.escape(sym)}\b", p.read_text(encoding="utf-8")):
        return f"anchor {anchor!r}: {file_part} has no `{sym}`"
    return None


def check_deprecations(repo: Path,
                       target_version: str | None = None) -> list[Finding]:
    """STD row 24 — registry integrity and declared-removal enforcement.

    R1  bijection: every record has >=1 presence proof, and every warn_used
        literal resolves to a record.
    R2  a COMPAT record's removed_in must be a major (X.0.0).
    R3  target_version >= removed_in while the surface is still present.

    target_version defaults to the current pyproject version, which catches
    "we already shipped past a declared removal".
    """
    findings: list[Finding] = []
    src_rel = _DEPRECATIONS_SRC

    if not (repo / _DEPRECATIONS_SRC).exists():
        return [Finding("deprecations", "error", src_rel, "registry module missing")]

    records = _parse_registry(repo)
    # A check that cannot fail is worse than no check. Don't early-return here:
    # an empty registry alongside a live warn_used() call site is still an R1a
    # bijection failure and must be reported too.
    if not records and not _registry_declared_empty(repo):
        findings.append(Finding("deprecations", "error", src_rel,
                        _REGISTRY_EMPTY_MSG))

    call_sites = _warn_used_surfaces(repo)
    registered = {r.get("surface") for r in records}

    # R1a: no unregistered warn_used literal.
    for surface, sites in sorted(call_sites.items()):
        if surface not in registered:
            findings.append(Finding(
                "deprecations", "error", sites[0],
                f"warn_used({surface!r}) is not in the registry "
                f"({src_rel}) — add a record or fix the literal"))

    for rec in records:
        surface = rec.get("surface") or "<unnamed>"
        function = rec.get("function")
        removed_in = rec.get("removed_in") or ""

        # R1b: every record needs a presence proof.
        if function == "shim":
            anchor = rec.get("anchor")
            if not anchor:
                findings.append(Finding("deprecations", "error", src_rel,
                                        f"{surface}: shim record has no anchor"))
            else:
                msg = _anchor_error(repo, anchor)
                if msg:
                    findings.append(Finding("deprecations", "error", src_rel,
                                            f"{surface}: {msg}"))
        else:
            if rec.get("anchor"):
                findings.append(Finding(
                    "deprecations", "error", src_rel,
                    f"{surface}: compat record carries an anchor; presence is "
                    f"proven by its warn_used call sites"))
            if surface not in call_sites:
                findings.append(Finding(
                    "deprecations", "error", src_rel,
                    f"{surface}: no warn_used({surface!r}) call site — the "
                    f"record is vestigial; delete it, or add the call at the "
                    f"read path"))

        # R2: compat removals ride a major.
        if function == "compat" and not re.fullmatch(r"\d+\.0\.0", removed_in):
            findings.append(Finding(
                "deprecations", "error", src_rel,
                f"{surface}: compat removed_in={removed_in!r} is not a major "
                f"(X.0.0) — removing a working read path is breaking"))
        if function == "shim" and not re.fullmatch(r"\d+\.\d+\.0", removed_in):
            findings.append(Finding(
                "deprecations", "error", src_rel,
                f"{surface}: shim removed_in={removed_in!r} is not X.Y.0"))

        # R3: overdue removal.
        target = target_version or _pyproject_version(repo)
        if target and _ver(target) >= _ver(removed_in) > (0, 0, 0):
            still_present = (surface in call_sites) or bool(rec.get("anchor"))
            if still_present:
                findings.append(Finding(
                    "deprecations", "error", src_rel,
                    f"{surface}: declared removed_in={removed_in} and the "
                    f"release target is {target} — the surface is still "
                    f"present. Delete it (and this record) before releasing."))
    return findings


# ===========================================================================
# Group: semver_bump  (STD row 3 — declared bump selection)
# ===========================================================================

# Keep a Changelog section -> the bump it implies (row 13 supplies the
# vocabulary; SemVer §§6-8 supply the mapping).
_SECTION_BUMP = {
    "Added": "minor",
    "Changed": "patch",      # a breaking Changed must say **Breaking:**
    "Deprecated": "minor",
    # Removed is the default only; `_removed_block_bump` refines it per entry
    # against the deprecation registry (a shim removal is not breaking).
    "Removed": "major",
    "Fixed": "patch",
    "Security": "patch",
}

_ACCUMULATOR = "docs/release-notes/unreleased.md"


def _historical_registry(repo: Path) -> dict[str, str]:
    """Map surface -> `function` for every surface the registry has *ever*
    held, working-tree records included.

    A removal deletes its record in the same commit that deletes the surface,
    so by the time the release is cut the working-tree registry can no longer
    say whether the thing named in `## Removed` was a `shim` (already failing —
    deleting it breaks nothing) or a `compat` (still working — deleting it is
    breaking). The last revision of `deprecations.py` that carried the record
    answers that definitively, and `git show` plus the same AST reader recovers
    it without a tombstone table to keep in sync.

    Newest revision wins, so a record edited before removal is read as it last
    stood. Returns only the working-tree records when git is unavailable or the
    file has no history; every caller must treat a *missing* surface as
    "unknown", never as "non-breaking".
    """
    out: dict[str, str] = {}
    try:
        log = subprocess.run(
            ["git", "-C", str(repo), "log", "--format=%H", "--",
             _DEPRECATIONS_SRC],
            capture_output=True, text=True, timeout=30, check=False)
        shas = log.stdout.split() if log.returncode == 0 else []
    except (OSError, subprocess.SubprocessError):
        shas = []
    # Oldest first, so a newer revision overwrites an older reading; the
    # working tree is applied last and always wins.
    for sha in reversed(shas):
        try:
            blob = subprocess.run(
                ["git", "-C", str(repo), "show",
                 f"{sha}:{_DEPRECATIONS_SRC}"],
                capture_output=True, text=True, timeout=30, check=False)
        except (OSError, subprocess.SubprocessError):
            continue
        if blob.returncode != 0:
            continue
        for rec in _parse_registry_source(blob.stdout):
            surface, function = rec.get("surface"), rec.get("function")
            if surface and function:
                out[surface] = function
    for rec in _parse_registry(repo):
        surface, function = rec.get("surface"), rec.get("function")
        if surface and function:
            out[surface] = function
    return out


def _removed_block_bump(block: str, history: dict[str, str]) -> tuple[str, str]:
    """The bump a `## Removed` entry implies, plus the reason.

    Default is major — removing something is breaking until proven otherwise,
    and every failure mode here (no repo, git missing, an unrecognised surface,
    a surface that predates the registry) lands on that default. Only a block
    naming at least one known surface, all of whose records are `shim`,
    weakens to minor: standards row 24 defines a shim as a surface that already
    fails, kept solely to name its replacement, so deleting it changes an error
    message's helpfulness rather than the contract.
    """
    named = [(surf, fn) for surf, fn in history.items() if surf in block]
    if not named:
        return "major", ""
    compat = [surf for surf, fn in named if fn != "shim"]
    if compat:
        return "major", f"compat surface `{compat[0]}`"
    return "minor", "shim surface `%s`" % named[0][0]


def derive_bump(text: str, repo: Path | None = None) -> tuple[str | None, str]:
    """Required bump for an accumulator body, plus the evidence for it.

    Returns (bump, evidence); bump is None when the accumulator has no authored
    entries (tools/release.sh already hard-fails that case, so this does not
    duplicate the error). The strongest signal present wins. A `**Breaking:**`
    marker forces major regardless of the section it sits in — which is the
    documented residual risk of deriving from sections: a breaking `Changed`
    entry that omits the marker reads as patch. release.sh prints this evidence
    so the inference is auditable.

    `## Removed` is the one section whose bump is not fixed by the heading
    alone. Standards row 24 splits a removal two ways — deleting a `compat`
    surface breaks a configuration that currently works (major), while deleting
    a `shim` deletes something that already failed (minor) — so when `repo` is
    given, each Removed entry is resolved against the deprecation registry's
    history (:func:`_historical_registry`) and only an all-shim entry weakens to
    minor. Without `repo`, or for anything the registry cannot identify, Removed
    stays major: the derivation never guesses in the weakening direction.

    The marker is searched for across the entry's whole block, not just its
    bullet line: an entry opens with a bold `**`<ID>` — title.**` lead, so
    `**Breaking:**` starts the body and lands on a continuation line whenever
    the title fills the first one.
    """
    # Blank the comments rather than delete them, so the line numbers in the
    # evidence still point into the file as written.
    body = _HTML_COMMENT_RE.sub(lambda m: "\n" * m.group(0).count("\n"), text)
    history = _historical_registry(repo) if repo is not None else {}
    best: str | None = None
    evidence = "no authored entries"
    section: str | None = None
    blocks: list[tuple[int, str | None, list[str]]] = []
    for lineno, line in enumerate(body.splitlines(), start=1):
        m = re.match(r"^##\s+(\w+)\s*$", line)
        if m:
            section = m.group(1)
            continue
        if line.lstrip().startswith("- "):
            blocks.append((lineno, section, [line]))
        elif blocks:
            blocks[-1][2].append(line)
    for lineno, sect, block in blocks:
        if "**Breaking:**" in "\n".join(block):
            candidate, why = "major", f"**Breaking:** marker, line {lineno}"
        elif sect == "Removed":
            candidate, why_surface = _removed_block_bump(
                "\n".join(block), history)
            why = f"## Removed, line {lineno}"
            if why_surface:
                why = f"## Removed ({why_surface}), line {lineno}"
        elif sect is not None and sect in _SECTION_BUMP:
            candidate = _SECTION_BUMP[sect]
            why = f"## {sect}, line {lineno}"
        else:
            continue
        if best is None or BUMP_ORDER.index(candidate) > BUMP_ORDER.index(best):
            best, evidence = candidate, why
    return best, evidence


def check_semver_bump(repo: Path,
                      target_version: str | None = None) -> list[Finding]:
    """STD row 3 — declared bump selection.

    R4  a registry record whose removed_in equals the release target must be
        named by a `## Removed` entry in the accumulator, so a removal cannot
        ship undocumented (ties row 3 to row 13).

    The bump comparison itself is a release-time concern and lives behind
    --require-bump / --derive-bump, not in this group: `make pre-release` runs
    before the bump is chosen.
    """
    findings: list[Finding] = []
    acc = repo / _ACCUMULATOR
    if not acc.exists():
        return [Finding("semver_bump", "error", _ACCUMULATOR, "missing")]
    text = acc.read_text(encoding="utf-8")

    target = target_version or _pyproject_version(repo)
    if not target:
        return findings

    body = _HTML_COMMENT_RE.sub("", text)
    # The `## Removed` section body, for surface-name matching.
    removed_block = ""
    section = None
    for line in body.splitlines():
        m = re.match(r"^##\s+(\w+)\s*$", line)
        if m:
            section = m.group(1)
            continue
        if section == "Removed":
            removed_block += line + "\n"

    records = _parse_registry(repo)
    # Same distinction as check_deprecations: "registry unreadable" (error) is
    # not the same as "registry read, nothing due" (empty findings is a clean
    # pass). Don't let an unreadable registry fall through as the latter.
    if not records:
        if not _registry_declared_empty(repo):
            findings.append(Finding("semver_bump", "error", _DEPRECATIONS_SRC,
                            _REGISTRY_EMPTY_MSG))
        return findings

    for rec in records:
        surface = rec.get("surface") or ""
        removed_in = rec.get("removed_in") or ""
        if not surface or _ver(removed_in) != _ver(target):
            continue
        if surface not in removed_block:
            findings.append(Finding(
                "semver_bump", "error", _ACCUMULATOR,
                f"{surface} is declared removed_in={removed_in} (the release "
                f"target) but no `## Removed` entry names it — a removal must "
                f"not ship undocumented"))
    return findings


# ===========================================================================
# Driver
# ===========================================================================

# ===========================================================================
# Group: release_gates  (release-gate completeness, STD row 27)
# ===========================================================================

# `pre-release` prerequisites deliberately left to the heavier tier: the full
# suite is minutes, not seconds (docs/RELEASE-CHECKLIST.md "Which command
# does what"), and the end-to-end tier (3.5.0-DEV21) is minutes too, needs
# podman, and fetches from the AUR, so it could not be a deterministic gate.
# The live-mirror tier (`test-live`, 3.5.0-DEV24) reads whatever the repos
# hold today, which is its point, and so is not deterministic either.
_RELEASE_GATE_EXEMPT = {"test", "e2e", "test-live"}
_PRE_RELEASE_RE = re.compile(r"^pre-release:([^#\n]*)", re.MULTILINE)
_RELEASE_MAKE_RE = re.compile(r"\bmake\s+(?:--no-print-directory\s+)?([a-z][\w-]*)")
_MAKE_VAR_REF_RE = re.compile(r"\$\((\w+)\)")


def _expand_make_vars(words: list[str], text: str) -> list[str]:
    """Expand ``$(VAR)`` prerequisites from simple ``VAR :=``/``VAR =`` lines
    (the `GATES` list, 3.5.0-DEV8); anything else is kept verbatim."""
    out: list[str] = []
    for word in words:
        ref = _MAKE_VAR_REF_RE.fullmatch(word)
        if ref is None:
            out.append(word)
            continue
        m = re.search(rf"^{ref.group(1)}\s*:?=([^#\n]*)", text, re.MULTILINE)
        out.extend(m.group(1).split() if m else [word])
    return out


def check_release_gates(repo: Path) -> list[Finding]:
    """Every static-analysis gate `make pre-release` runs must also be run by
    `tools/release.sh`.

    `pre-release` is advisory — nothing makes anyone run it — while the release
    script is the gate a release cannot skip. A check only the former runs is a
    check a tag can ship without: v3.2.0 shipped four pyright errors that way,
    one a live crash (3.2.0-STD1). Diffing the two sets keeps the checklist's
    gate table from silently diverging again.
    """
    makefile = repo / "Makefile"
    script = repo / "tools" / "release.sh"
    if not makefile.is_file() or not script.is_file():
        return []
    text = makefile.read_text(encoding="utf-8")
    m = _PRE_RELEASE_RE.search(text)
    if m is None:
        return [Finding("release_gates", "error", "Makefile",
                        "no `pre-release:` target to compare the release preflight against")]
    pre = set(_expand_make_vars(m.group(1).split(), text)) - _RELEASE_GATE_EXEMPT
    called = set(_RELEASE_MAKE_RE.findall(script.read_text(encoding="utf-8")))
    findings = [
        Finding("release_gates", "error", "tools/release.sh",
                f"`make pre-release` runs `{gate}` but the release preflight does "
                "not — a tag could ship with it failing (STD row 27)")
        for gate in sorted(pre - called)
    ]
    # A gate that can block a release must be deterministic: an unpinned
    # `uv run --with <tool>` resolves the newest release on every run, so a
    # tool update alone can turn a release red (3.2.0-STD1).
    recipes = _make_recipes(text)
    for gate in sorted(pre & called):
        for tool in _UNPINNED_WITH_RE.findall(recipes.get(gate, "")):
            findings.append(Finding(
                "release_gates", "error", "Makefile",
                f"release gate `{gate}` runs an unpinned `--with {tool}` — pin it "
                f"(`--with {tool}==<version>`) so a tool release cannot change the "
                "gate's verdict (STD row 27)"))
    return findings


_UNPINNED_WITH_RE = re.compile(r"--with\s+([A-Za-z0-9_.-]+)(?![A-Za-z0-9_.-]*[=<>~])")


# ===========================================================================
# Group: em_dash  (user-facing prose — STD row 30, 3.4.0-DOC2)
# ===========================================================================

_EM_DASH = "—"
# Prose a user reads. ROADMAP and release notes are out of scope: their
# ``- **`<ID>` — <title>.**`` lead is a lint-enforced format, not prose.
_EM_DASH_FILES = ("README.md", "man/sysforge.1.scd.in", "man/sysforge.1")
_EM_DASH_GLOBS = ("docs/guides/*.md", "docs/concepts/*.md", "completions/*")
_EM_DASH_MSG = "em-dash (U+2014); use a comma, colon, period or parentheses"


def _docstring_nodes(tree: ast.AST) -> set[ast.AST]:
    out: set[ast.AST] = set()
    for n in ast.walk(tree):
        if (isinstance(n, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
                and n.body and isinstance(n.body[0], ast.Expr)):
            out.add(n.body[0].value)
    return out


def check_em_dash(repo: Path) -> list[Finding]:
    findings: list[Finding] = []
    paths = [repo / f for f in _EM_DASH_FILES]
    for pattern in _EM_DASH_GLOBS:
        paths.extend(sorted(repo.glob(pattern)))
    for path in paths:
        if not path.is_file():
            continue
        rel = path.relative_to(repo)
        for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if _EM_DASH in line:
                findings.append(Finding("em_dash", "error", f"{rel}:{n}", _EM_DASH_MSG))
    # Every string literal under sysforge/ can reach the user: --help text,
    # log and prompt messages, exception text, generated-file headers.
    # Docstrings are developer prose and stay out; so does a literal that is
    # only the glyph (an empty-cell placeholder or a glyph-table key).
    pkg = repo / "sysforge"
    for py in sorted(pkg.rglob("*.py")) if pkg.is_dir() else []:
        rel = py.relative_to(repo)
        tree = ast.parse(py.read_text(encoding="utf-8"), filename=str(rel))
        skip = _docstring_nodes(tree)
        for node in ast.walk(tree):
            if (isinstance(node, ast.Constant) and isinstance(node.value, str)
                    and node not in skip and _EM_DASH in node.value
                    and node.value.strip() != _EM_DASH):
                findings.append(Finding("em_dash", "error", f"{rel}:{node.lineno}",
                                        f"string literal: {_EM_DASH_MSG}"))
    return findings


_STANDARDS_DOC = "docs/design/21-standards.md"


def check_standards_rows(repo: Path) -> list[Finding]:
    """Row numbers are one global sequence across both standards tables
    (3.4.0-STD2): a number is the row's identity, so a repeat makes every
    citation of it ambiguous. The "next row is N" counter must also be
    max + 1, since a stale counter is how a number gets reused."""
    path = repo / _STANDARDS_DOC
    if not path.is_file():
        return []
    text = path.read_text(encoding="utf-8")
    nums = [int(m) for m in re.findall(r"^\| (\d+) \|", text, flags=re.MULTILINE)]
    findings = [Finding("standards_rows", "error", _STANDARDS_DOC,
                        f"row {n} is used {nums.count(n)} times")
                for n in sorted(set(nums)) if nums.count(n) > 1]
    m = re.search(r"the next row is\s+(\d+)", text)
    if nums and m and int(m.group(1)) != max(nums) + 1:
        findings.append(Finding("standards_rows", "error", _STANDARDS_DOC,
                                f"next row counter says {m.group(1)}, "
                                f"expected {max(nums) + 1}"))
    return findings


def _make_recipes(text: str) -> dict[str, str]:
    """``{target: recipe text}`` for simple ``target:`` rules (tab-led lines)."""
    recipes: dict[str, str] = {}
    current = None
    for line in text.splitlines():
        if line.startswith("\t") and current:
            recipes[current] += line + "\n"
            continue
        m = re.match(r"^([A-Za-z0-9_.-]+):(?!=)", line)
        current = m.group(1) if m else None
        if current:
            recipes.setdefault(current, "")
    return recipes



# ---------------------------------------------------------------------------
# Group: design_refs (3.5.0-DEV10)
# ---------------------------------------------------------------------------

_REF_FILES = ("CLAUDE.md", "sysforge/CLAUDE.md")
_REF_GLOBS = ("docs/design/*.md", "sysforge/**/*.py")
_REF_STOP = re.compile(r"\s*(?:→|->|—|[,;:()]|\.(?:\s|$)|$)")


def _norm_heading(text: str) -> str:
    text = re.sub(r"[`*]", "", text).lower()
    return re.sub(r"[\s/&]+", " ", text).strip(" .")


def _ref_target(text: str) -> str:
    """The section a `§` reference names, before any `→ subsection` or prose."""
    if text.startswith("`"):
        end = text.find("`", 1)
        return text[: end + 1] if end > 0 else text
    m = _REF_STOP.search(text)
    return text[: m.start()] if m else text


def _ref_resolves(target: str, headings: list[str], slugs: set[str],
                  rows: set[str], repo_root: Path) -> bool:
    t = target.strip()
    m = re.match(r"(\d+)(?:-([a-z-]+))?\b", t)  # §07, §22 privilege seam, §21-standards
    if m:
        return m.group(1).zfill(2) in slugs and (not m.group(2) or m.group(2) in slugs)
    first = t.split(" ")[0].strip("`")
    if first.endswith(".md"):
        return any((repo_root / d / first).is_file()
                   for d in (".", "docs", "docs/design", "docs/design/verbs"))
    if first in slugs:                             # §primitives-layer `resource_guard.py`
        return True
    m = re.match(r"(?:standards )?row (\d+)", t, re.IGNORECASE)
    if m:
        return m.group(1) in rows
    norm = _norm_heading(t)
    if norm.replace(" ", "-").strip("`") in slugs:
        return True
    words = norm.split(" ")
    for n in range(len(words), 0, -1):
        prefix = " ".join(words[:n])
        if len(prefix) >= 3 and any(h.startswith(prefix) or prefix in h.split(" → ")
                                    for h in headings):
            return True
        # a module name (`update.py`, `build_state`) resolves to any heading naming it
        if n == 1 and any(prefix.removesuffix(".py") in h for h in headings):
            return True
    return False


def check_design_refs(repo: Path) -> list[Finding]:
    """Every `§Section` reference names a section that exists (3.5.0-DEV10).

    Lenient on purpose: a reference resolves to a DESIGN.md heading that one of
    its leading word-prefixes starts, a design file number (`§07`) or slug
    (`§primitives-layer`), a standards row, or a heading naming the module it
    cites. What it catches is a reference whose section never existed or was
    renamed away, such as design 07's `§Toolchain-variant drift detection`.
    """
    design = repo / "DESIGN.md"
    if not design.is_file():
        return []
    # Headings, plus the bold run-in leads (`**Shipped-file checks.** ...`)
    # this design uses as sub-headings.
    headings = []
    for line in design.read_text(encoding="utf-8").splitlines():
        if re.match(r"#{1,5} ", line):
            headings.append(_norm_heading(line.lstrip("#")))
        elif lead := re.match(r"(?:- )?\*\*([^*]+)\*\*", line):
            headings.append(_norm_heading(lead.group(1)))
    slugs = set()
    for f in (repo / "docs/design").glob("*.md"):
        num, _, slug = f.stem.partition("-")
        slugs |= {num, slug}
    std = repo / _STANDARDS_DOC
    rows = set(re.findall(r"^\| (\d+) \|", std.read_text(encoding="utf-8"), re.MULTILINE)
               ) if std.is_file() else set()
    paths = [repo / f for f in _REF_FILES]
    for pattern in _REF_GLOBS:
        paths.extend(sorted(repo.glob(pattern)))
    findings: list[Finding] = []
    for path in paths:
        if not path.is_file():
            continue
        rel = path.relative_to(repo)
        for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            for m in re.finditer(r"(?<!§)§(?!§)(\S[^\n]{0,80})", line):
                # Quoted in an inline code span, it is an example, not a reference.
                if line[:m.start()].count("`") % 2:
                    continue
                # An external spec's section (RFC 7231 §7.1.3, SemVer §§6–8).
                if re.search(r"RFC \d+\s*$", line[:m.start()]) or re.match(
                        r"\d+\.\d", m.group(1)):
                    continue
                target = _ref_target(m.group(1))
                if target and not _ref_resolves(target, headings, slugs, rows, repo):
                    findings.append(Finding(
                        "design_refs", "error", f"{rel}:{n}",
                        f"§{target} names no DESIGN.md section, design file or "
                        "standards row"))
    return findings


# ---------------------------------------------------------------------------
# Group: retired_names (3.5.0-DEV12)
# ---------------------------------------------------------------------------

_RETIRED_FILE = "tools/retired_names.toml"
# Files that describe a removal on purpose.
# Tests check that old names are refused; DESIGN.md is generated from
# docs/design/, which is checked.
_RETIRED_ALWAYS_ALLOWED = ("docs/release-notes/*", "ROADMAP.md", "docs/ROADMAP-ABANDONED.md",
                           _RETIRED_FILE, "tests/*", "DESIGN.md")


def _tracked_text_files(repo: Path) -> list[Path]:
    try:
        out = subprocess.run(["git", "-C", str(repo), "ls-files", "-z"], capture_output=True,
                             check=True).stdout.decode()
        names = [n for n in out.split("\0") if n]
    except (OSError, subprocess.CalledProcessError):
        names = [str(p.relative_to(repo)) for p in repo.rglob("*")
                 if p.is_file() and ".git" not in p.parts]
    return [repo / n for n in names]


def check_retired_names(repo: Path) -> list[Finding]:
    """No retired name survives outside the files allowed to name it.

    The registry is tools/retired_names.toml. Each name is matched as a whole
    word (a neighbouring letter, digit, `_` or `-` makes it another word), in
    every tracked text file, comments and completions included: a big rename
    leaves old names in comments and design prose, which no parser reads.
    """
    import fnmatch
    import tomllib
    reg = repo / _RETIRED_FILE
    if not reg.is_file():
        return []
    entries = tomllib.loads(reg.read_text(encoding="utf-8")).get("retired", [])
    findings: list[Finding] = []
    pats = [(e, re.compile(r"(?<![\w-])" + re.escape(e["name"]) + r"(?![\w-])"))
            for e in entries]
    for path in _tracked_text_files(repo):
        rel = str(path.relative_to(repo))
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        for entry, pat in pats:
            allowed = (*_RETIRED_ALWAYS_ALLOWED, *entry.get("allow", ()))
            if any(fnmatch.fnmatch(rel, g) for g in allowed):
                continue
            for m in pat.finditer(text):
                n = text.count("\n", 0, m.start()) + 1
                findings.append(Finding(
                    "retired_names", "error", f"{rel}:{n}",
                    f"{entry['name']} was retired by {entry['id']}; use {entry['use']} "
                    f"(or allow this file in {_RETIRED_FILE})"))
    return findings

# ---------------------------------------------------------------------------
# Group: design_tree (4.0.0-DEV7) — design 04's Installed layout names every
# installed path and state file. The sysforge/ package tree above it is
# generated by tools/build_design.py and guarded by `make check-design`.
# ---------------------------------------------------------------------------

_TREE_DOC = "docs/design/04-directory-structure.md"


def _installed_section(repo: Path) -> str | None:
    path = repo / _TREE_DOC
    if not path.is_file():
        return None
    text = path.read_text(encoding="utf-8")
    m = re.search(r"^### Installed\n(.*?)(?=^#{2,4} )", text, re.MULTILINE | re.DOTALL)
    return m.group(1) if m else None


def _pkgbuild_destinations(repo: Path) -> list[str]:
    """Paths `package()` installs (`"$pkgdir/usr/..."`, `"$_conf/x.toml"`) and the
    directories its tmpfiles.d lines create (`d /var/lib/sysforge ...`)."""
    pkgbuild = repo / "PKGBUILD"
    if not pkgbuild.is_file():
        return []
    text = pkgbuild.read_text(encoding="utf-8")
    # `local _conf="$pkgdir/etc/sysforge"`: a destination shorthand.
    conf = re.search(r'_conf="\$pkgdir(/[^"$]+)"', text)
    conf_dir = conf.group(1) if conf else "/etc/sysforge"
    dests = re.findall(r'"\$pkgdir(/[^"$]+)"', text)
    dests += [conf_dir + d for d in re.findall(r'"\$_conf(/[^"$]+)"', text)]
    dests += re.findall(r"printf 'd (/\S+) ", text)
    return [d for d in dests if d not in ("/", "/etc/sysforge")]


def _state_dir_files(repo: Path) -> dict[str, str]:
    """Names the code joins onto a state-dir path (`state_dir / "bench.toml"`,
    `Path(state_dir) / FILENAME`), each with the first module that does: the
    left operand's source mentions `state`, the right is a string literal or a
    module-level string constant. A join it cannot see goes unchecked, never
    falsely reported."""
    import ast
    found: dict[str, str] = {}
    for py in sorted((repo / "sysforge").rglob("*.py")):
        if "__pycache__" in py.parts:
            continue
        src = py.read_text(encoding="utf-8")
        try:
            tree = ast.parse(src)
        except SyntaxError:
            continue
        consts: dict[str, str] = {}
        for node in tree.body:
            targets = ([node.target] if isinstance(node, ast.AnnAssign)
                       else node.targets if isinstance(node, ast.Assign) else [])
            value = getattr(node, "value", None)
            if isinstance(value, ast.Constant) and isinstance(value.value, str):
                consts |= {t.id: value.value for t in targets if isinstance(t, ast.Name)}
        for node in ast.walk(tree):
            if not (isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div)):
                continue
            if "state" not in (ast.get_source_segment(src, node.left) or "").lower():
                continue
            right = node.right
            name = (right.value if isinstance(right, ast.Constant) and isinstance(right.value, str)
                    else consts.get(right.id) if isinstance(right, ast.Name) else None)
            # `sysforge` is the XDG fallback's own directory, not a file in it.
            if name and name != "sysforge" and "/" not in name:
                found.setdefault(name, py.relative_to(repo).as_posix())
    return found


def check_design_tree(repo: Path) -> list[Finding]:
    """Every installed path and state file appears in design 04's Installed
    layout (4.0.0-DEV7). The hand-kept list had lost three of the six shipped
    configs, the hooks, completions and man page, and most state files."""
    section = _installed_section(repo)
    if section is None:
        return []

    def named(name: str) -> bool:
        return re.search(rf"(?<![\w.-]){re.escape(name)}(?![\w-])", section) is not None

    findings: list[Finding] = []
    for dest in _pkgbuild_destinations(repo):
        if not (named(dest) or named(dest.rsplit("/", 1)[-1])):
            findings.append(Finding("design_tree", "error", _TREE_DOC,
                                    f"the PKGBUILD installs `{dest}`, which Installed does "
                                    "not name"))
    for name, where in sorted(_state_dir_files(repo).items()):
        if not named(name):
            findings.append(Finding("design_tree", "error", _TREE_DOC,
                                    f"{where} keeps `{name}` in the state dir, which "
                                    "Installed does not name"))
    return findings


# ---------------------------------------------------------------------------
# Group: design_flags (4.0.0-DEV8) — a flag the design names in a code span
# exists. `--track-deps`, `--check-drift` and `--standalone` were all written
# down as sysforge flags and none ever was one.
# ---------------------------------------------------------------------------

# A code span that is only a flag: `--foo`, `--foo=X`, `--foo VALUE`,
# `--foo/--no-foo`. A span that opens with a command word is that command's,
# and only `sysforge …` spans are ours.
_BARE_FLAG_SPAN_RE = re.compile(
    r"--[a-z][\w-]*(?:[= ][^\s/`]+)?(?:\s*/\s*--[a-z][\w-]*(?:[= ][^\s/`]+)?)*")
_FLAG_RE = re.compile(r"--[a-z][a-z0-9-]*[a-z0-9]")
# Flags of other tools the design discusses but sysforge never passes (a flag
# it passes is found in the code's string literals). Name the owner.
_EXTERNAL_FLAGS = {
    "--console": "systemd-nspawn",
    "--keep-unit": "systemd-run",
    "--slice": "systemd-run",
    "--log": "makechrootpkg",
    "--prune": "git (an example of a name left to the per-command check)",
}


def _string_literal_flags(repo: Path) -> set[str]:
    """Flags sysforge or its tooling actually passes: every non-docstring
    string literal in sysforge/ and tools/ Python, plus tools/ shell and the
    Makefile. A docstring alone does not count; that is how a phantom flag
    reads as real."""
    import ast
    flags: set[str] = set()
    for base in ("sysforge", "tools"):
        for py in sorted((repo / base).rglob("*.py")):
            try:
                tree = ast.parse(py.read_text(encoding="utf-8"))
            except (SyntaxError, UnicodeDecodeError):
                continue
            docstrings = {
                id(n.body[0].value) for n in ast.walk(tree)
                if isinstance(n, (ast.Module, ast.ClassDef, ast.FunctionDef,
                                  ast.AsyncFunctionDef))
                and n.body and isinstance(n.body[0], ast.Expr)
                and isinstance(n.body[0].value, ast.Constant)}
            for n in ast.walk(tree):
                if (isinstance(n, ast.Constant) and isinstance(n.value, str)
                        and id(n) not in docstrings):
                    flags.update(_FLAG_RE.findall(n.value))
    for path in [*sorted((repo / "tools").rglob("*.sh")), repo / "Makefile"]:
        if path.is_file():
            flags.update(_FLAG_RE.findall(path.read_text(encoding="utf-8")))
    return flags


def _cli_flags(repo: Path) -> set[str] | None:
    """Every long flag spelling on every command, from the surface snapshot
    (`make check-surface` keeps it current)."""
    import json
    path = repo / "tests/data/surface.json"
    if not path.is_file():
        return None
    commands = json.loads(path.read_text(encoding="utf-8")).get("commands", {})
    return {f for cmd in commands.values() for f in cmd.get("flags", {})}


def check_design_flags(repo: Path) -> list[Finding]:
    """A `--flag` the design names (alone in a code span, or in a `sysforge …`
    span) is a real CLI flag, a retired name (the `retired_names` group owns
    those), a flag the code or tooling passes to another program, or a listed
    external flag. Fenced blocks are skipped: they quote other tools' sessions."""
    import tomllib
    cli = _cli_flags(repo)
    if cli is None:
        return []
    reg = repo / _RETIRED_FILE
    retired = ({e["name"] for e in tomllib.loads(reg.read_text(encoding="utf-8"))
                .get("retired", [])} if reg.is_file() else set())
    known = cli | retired | set(_EXTERNAL_FLAGS) | _string_literal_flags(repo)
    findings: list[Finding] = []
    for md in sorted((repo / "docs/design").rglob("*.md")):
        rel = md.relative_to(repo).as_posix()
        text = re.sub(r"^\s*```.*?^\s*```", "", md.read_text(encoding="utf-8"),
                      flags=re.MULTILINE | re.DOTALL)
        seen: set[str] = set()
        for span in _inline_code(text):
            span = span.strip()
            if not (_BARE_FLAG_SPAN_RE.fullmatch(span) or span.startswith("sysforge ")):
                continue
            for flag in _FLAG_RE.findall(span):
                if flag not in known and flag not in seen:
                    seen.add(flag)
                    findings.append(Finding(
                        "design_flags", "error", rel,
                        f"names `{flag}`, which no sysforge command has (and the code "
                        f"never passes to another tool); if it is another program's, "
                        f"add it to _EXTERNAL_FLAGS in tools/check_standards.py"))
    return findings


# Flags resolved through config.resolve_flag_default (the store_true form) that
# may stay on-only, each with the reason. A default-on setting whose config can
# turn it off has no per-run way back on; 4.0.1-F2 decides those.
_ON_ONLY_FLAGS: dict[str, str] = {}


def _negation(flag: str) -> str:
    return "--" + flag[5:] if flag.startswith("--no-") else "--no-" + flag[2:]


def check_flag_negation(repo: Path) -> list[Finding]:
    """A flag resolved against a config default by
    ``config.resolve_flag_default`` (``store_true``, so it can only say yes)
    has its opposite on the same command, or a global one, so a run can undo
    what the config sets (4.0.1-B7: ``--reuse-built`` and five others could
    not). A ``--X``/``--no-X`` pair resolved by ``resolve_tristate_flag``
    satisfies this by construction. Exceptions live in ``_ON_ONLY_FLAGS``."""
    import json
    path = repo / "tests/data/surface.json"
    if not path.is_file():
        return []
    commands = {name: set(c.get("flags", {})) for name, c in
                json.loads(path.read_text(encoding="utf-8")).get("commands", {}).items()}
    global_flags = commands.get("", set())
    findings: list[Finding] = []
    for py in sorted((repo / "sysforge").rglob("*.py")):
        rel = py.relative_to(repo).as_posix()
        try:
            tree = ast.parse(py.read_text(encoding="utf-8"))
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if not (isinstance(node, ast.Call) and len(node.args) >= 2):
                continue
            fn = node.func
            name = fn.id if isinstance(fn, ast.Name) else getattr(fn, "attr", None)
            attr = node.args[1]
            if name != "resolve_flag_default" or not (
                    isinstance(attr, ast.Constant) and isinstance(attr.value, str)):
                continue
            flag = "--" + attr.value.replace("_", "-")
            if flag in _ON_ONLY_FLAGS:
                continue
            owners = [c for c, flags in commands.items() if flag in flags]
            if not owners:
                findings.append(Finding(
                    "flag_negation", "error", f"{rel}:{node.lineno}",
                    f"resolve_flag_default reads {attr.value!r}, but no command has "
                    f"{flag}; name the dest after its flag"))
                continue
            opposite = _negation(flag)
            missing = [f"`sysforge {c}`" if c else "global" for c in owners
                       if opposite not in commands[c] | global_flags]
            if missing:
                findings.append(Finding(
                    "flag_negation", "error", f"{rel}:{node.lineno}",
                    f"{flag} falls back to a config default but has no {opposite} "
                    f"({', '.join(missing)}), so a run cannot undo the config; make "
                    f"it argparse.BooleanOptionalAction (default=None) resolved by "
                    f"config.resolve_tristate_flag, or list it in _ON_ONLY_FLAGS "
                    f"with the reason"))
    return findings


GROUPS = {
    "paths":          check_paths,
    "spdx":           check_spdx,
    "changelog":      check_changelog,
    "encoding":       check_encoding,
    "claude_md":      check_claude_md,
    "roadmap_ids":    check_roadmap_ids,
    "run_seam":       check_run_seam,
    "privilege_seam": check_privilege_seam,
    "local_repo":     check_local_repo,
    "distro_portability": check_distro_portability,
    "deprecations":   check_deprecations,
    "semver_bump":    check_semver_bump,
    "release_gates":  check_release_gates,
    "em_dash":        check_em_dash,
    "standards_rows": check_standards_rows,
    "design_refs":    check_design_refs,
    "retired_names":  check_retired_names,
    "citations":      check_citations,
    "design_examples": check_design_examples,
    "design_tree":    check_design_tree,
    "design_flags":   check_design_flags,
    "flag_negation":  check_flag_negation,
}


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        description="Pre-release validator for sysforge standards compliance.",
    )
    p.add_argument("--warn", action="store_true",
                   help="downgrade errors to warnings (exit 0 on findings)")
    p.add_argument("--check", action="append", default=[],
                   help="run only this group (repeatable)")
    p.add_argument("--list", action="store_true", help="list groups and exit")
    p.add_argument("--repo", type=Path, default=REPO,
                   help="repo root to validate (default: this script's repo)")
    p.add_argument("--target-version", metavar="X.Y.Z",
                   help="version this release will ship as; version-relative "
                        "rules (overdue removals, release-note removal parity) "
                        "evaluate against it instead of the current "
                        "pyproject.toml version")
    p.add_argument("--next-id", metavar="TYPE",
                   help="print the next free roadmap ID and exit; a bare TYPE "
                        "(e.g. F) derives the current cycle from pyproject.toml, "
                        "or pass VERSION-TYPE (e.g. 2.2.0-F) for another cycle")
    p.add_argument("--derive-bump", action="store_true",
                   help="print the bump the accumulated release notes require "
                        "(major|minor|patch) and exit")
    p.add_argument("--require-bump", metavar="KIND",
                   help="exit non-zero if KIND (major|minor|patch) is weaker "
                        "than the accumulated release notes require; always "
                        "prints the derived value and its evidence")
    args = p.parse_args(argv)

    if args.target_version is not None and not re.fullmatch(r"\d+\.\d+\.\d+",
                                                args.target_version):
        print(f"ERROR: --target-version={args.target_version!r} is not strict "
              f"SemVer X.Y.Z", file=sys.stderr)
        return 2

    if args.next_id:
        try:
            print(next_id(args.repo.resolve(), args.next_id))
        except ValueError as e:
            print(str(e), file=sys.stderr)
            return 2
        return 0

    if args.derive_bump or args.require_bump is not None:
        if args.require_bump is not None and args.require_bump not in BUMP_ORDER:
            print(f"ERROR: --require-bump={args.require_bump!r} is not one of "
                  f"{BUMP_ORDER}", file=sys.stderr)
            return 2
        repo = args.repo.resolve()
        acc = repo / _ACCUMULATOR
        if not acc.exists():
            print(f"ERROR: {_ACCUMULATOR} is missing", file=sys.stderr)
            return 2
        bump, evidence = derive_bump(acc.read_text(encoding="utf-8"), repo)
        if bump is None:
            print(f"ERROR: {_ACCUMULATOR} has no authored entries",
                  file=sys.stderr)
            return 1
        if args.derive_bump:
            print(bump)
            return 0
        print(f"required = {bump} (from: {evidence})")
        required = str(args.require_bump)  # set: only --derive-bump returned above
        if BUMP_ORDER.index(required) < BUMP_ORDER.index(bump):
            print(f"ERROR: --bump={args.require_bump} is weaker than the "
                  f"accumulated release notes require ({bump})", file=sys.stderr)
            return 1
        return 0

    if args.list:
        for name in GROUPS:
            print(name)
        return 0

    selected = args.check or list(GROUPS.keys())
    unknown = [g for g in selected if g not in GROUPS]
    if unknown:
        print(f"unknown group(s): {unknown}", file=sys.stderr)
        return 2

    repo = args.repo.resolve()
    all_findings: list[Finding] = []
    for name in selected:
        try:
            fn = GROUPS[name]
            # Version-relative groups opt in by accepting target_version.
            if "target_version" in inspect.signature(fn).parameters:
                all_findings.extend(fn(repo, target_version=args.target_version))
            else:
                all_findings.extend(fn(repo))
        except Exception as e:
            all_findings.append(Finding(name, "error", "checker",
                                        f"check group crashed: {e!r}"))

    by_group: dict[str, list[Finding]] = {}
    for f in all_findings:
        by_group.setdefault(f.group, []).append(f)

    for group_name in selected:
        group_findings = by_group.get(group_name, [])
        if not group_findings:
            print(f"[OK]   {group_name}")
            continue
        worst = "FAIL" if any(f.severity == "error" for f in group_findings) else "WARN"
        print(f"[{worst}] {group_name}")
        for f in group_findings:
            print(f"  {f.severity.upper():5} {f.location}: {f.message}")

    error_count = sum(1 for f in all_findings if f.severity == "error")
    warn_count = sum(1 for f in all_findings if f.severity == "warn")
    print()
    print(f"summary: {error_count} error(s), {warn_count} warning(s)")
    if error_count and not args.warn:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3

# SPDX-FileCopyrightText: 2026 Keith Raghubar
#
# SPDX-License-Identifier: MIT

"""
tools/sync_config.py - adopt new shipped config defaults into a live config dir.

The shipped defaults under etc/sysforge/*.toml are kept up to date, but a live
config dir does not auto-update (by design). On an installed system pacman's
backup=()/.pacnew handles this; in a from-repo dev setup (SYSFORGE_CONFIG_DIR
pointed at a working tree) nothing does. This tool fills that gap.

It performs an **add-only**, comment-preserving merge: for each shipped TOML it
injects keys, tables, and their leading comment blocks that the live file is
missing, and never touches a value the live file already sets (even if the
shipped default changed). Arrays-of-tables ([[package]]) are user content and
are left entirely alone.

The merge is **key-anchored** — it can only carry comments that lead an active
key it injects. Pure documentation comments and *commented-out example*
settings (``# interactive = true``) have no key to anchor to, so when a shipped
file gains such content the live file lacks, a ``<name>.sfnew`` companion is
written beside the target (pacnew-style) for the operator to diff and adopt. The
companion is the shipped layout and comments carrying the live file's values and
its own sections (:func:`premerge`), so it parses to exactly what the live file
parses to and its diff shows only comment drift (4.0.1-B17). A stale ``.sfnew``
is removed once the drift is resolved. A commented example whose key the live
file sets, at any value, in the same table, is adopted and not drift.

tomlkit is a **dev-only** dependency, pulled into an ephemeral uv overlay by the
`make sync-config` target - it is intentionally not in pyproject.toml, so the
shipped runtime stays dependency-light.

Usage:
    python tools/sync_config.py [--dry-run] [--target DIR]

    --target DIR  live config dir to update (the dir that *contains* the
                  TOML files). Default: $SYSFORGE_CONFIG_DIR itself,
                  mirroring sysforge.primitives.paths.CONFIG_DIR resolution
                  (the env var is the config dir directly; falls back to
                  /etc/sysforge when SYSFORGE_CONFIG_DIR unset).
    --dry-run     report what would change; write nothing.
"""
from __future__ import annotations

import argparse
import os
import re
import shutil
import sys
import tomllib
from pathlib import Path

import tomlkit
from tomlkit.items import AoT, Table, Whitespace

REPO = Path(__file__).resolve().parent.parent
SHIPPED_DIR = REPO / "etc/sysforge"
# bootstrap.toml ships as /usr/share/sysforge/bootstrap.toml.example (per-host);
# it has no live counterpart - same exclusion as tools/check_shipped.py.
SKIP = {"bootstrap.toml"}


def _default_target() -> Path:
    # SYSFORGE_CONFIG_DIR is the config dir itself (mirrors paths.CONFIG_DIR),
    # not an FHS root prefix; fall back to the FHS system path when unset.
    val = os.environ.get("SYSFORGE_CONFIG_DIR")
    return Path(val) if val else Path("/etc/sysforge")


def _is_section(item) -> bool:
    return isinstance(item, (Table, AoT))


def _comment_signature(text: str) -> set[str]:
    """Normalized set of full-line comments in a TOML text.

    Captures both documentation comments and *commented-out example* settings
    (``# interactive = true``) — the content the key-anchored merge can't see
    because it isn't an active key. Leading ``#`` and surrounding whitespace are
    stripped so cosmetic spacing differences don't register as drift.
    """
    sig: set[str] = set()
    for raw in text.splitlines():
        stripped = raw.strip()
        if stripped.startswith("#"):
            sig.add(stripped.lstrip("#").strip())
    sig.discard("")
    return sig


def _active_signature(text: str) -> set[str]:
    """Normalized set of active (uncommented, non-blank) lines in a TOML text.

    The mirror of :func:`_comment_signature` over the *non-comment* lines, with the
    same ``strip`` normalization. Used to recognise a commented-out example the live
    file has already adopted by uncommenting it: a shipped ``# interactive = true``
    whose uncommented text matches an active ``interactive = true`` in the live file
    is not drift, so it must not trigger a ``.sfnew``.
    """
    sig: set[str] = set()
    for raw in text.splitlines():
        stripped = raw.strip()
        if stripped and not stripped.startswith("#"):
            sig.add(stripped)
    return sig


_HEADER_RE = re.compile(r"^\s*(\[\[?[^\[\]]+\]\]?)\s*$")
_COMMENTED_HEADER_RE = re.compile(r"^\s*#\s*(\[\[?[^\[\]]+\]\]?)\s*$")


def _live_headers(text: str) -> set[str]:
    """Set of section headers that are active (uncommented) in a TOML text."""
    return {m.group(1) for line in text.splitlines()
            if (m := _HEADER_RE.match(line))}


def _commented_headers(text: str) -> set[str]:
    """Set of section headers that appear commented out in a TOML text."""
    return {m.group(1) for line in text.splitlines()
            if (m := _COMMENTED_HEADER_RE.match(line))}


def _headers_commented_out_in_live(shipped_text: str, live_text: str) -> set[str]:
    """Headers active in *shipped* but only present commented out in *live*.

    The merge is add-only and key-anchored, so it can inject a missing table but
    can never flip an existing line from commented to active. That blind spot is
    dangerous rather than merely cosmetic: a commented-out header does not
    disable its section, it *reassigns* every key beneath it to the preceding
    table (or to the top level), so settings stay syntactically valid and are
    silently read from the wrong place — the mode that left a live packages.toml
    with an inert ``repo_mode`` under a stale ``# [build]``.

    :func:`_comment_signature` cannot see this: it only reports comments shipped
    has that live lacks, and activating a header *removes* the commented form
    from shipped. A header that is itself commented out in shipped is an example
    block (``#[group.cosmic]``), not a live section, so it is correctly excluded.
    """
    return (_live_headers(shipped_text)
            & _commented_headers(live_text)) - _live_headers(live_text)


# ---------------------------------------------------------------------------
# Line model shared by the drift check and the pre-merged companion (4.0.1-B17)
# ---------------------------------------------------------------------------

_KEY_RE = re.compile(r'^\s*([A-Za-z0-9_-]+(?:\s*\.\s*[A-Za-z0-9_-]+)*|"[^"]*")\s*=')
_EXAMPLE_RE = re.compile(r'^\s*#\s*([A-Za-z0-9_-]+(?:\s*\.\s*[A-Za-z0-9_-]+)*|"[^"]*")\s*=')
_SPAN_LIMIT = 400   # longest value (in lines) we look through for its end


def _key_name(raw: str) -> str:
    return re.sub(r"\s+", "", raw)


def _value_end(lines: list[str], i: int, commented: bool) -> int | None:
    """End (exclusive) of the ``key = value`` starting at ``lines[i]``.

    A value may run over several lines (an array, a multi-line string), so
    lines are fed to ``tomllib`` until they parse. ``commented`` reads a
    commented-out example (``#packages = [`` … ``#]``) the same way, every line
    of it uncommented. ``None`` when nothing parses: a prose line that merely
    looks like an assignment (``# a = b is how …``).
    """
    acc = ""
    for j in range(i, min(len(lines), i + _SPAN_LIMIT)):
        line = lines[j]
        if commented:
            stripped = line.lstrip()
            if not stripped.startswith("#"):
                return None
            line = stripped[1:]
        acc += line + "\n"
        try:
            tomllib.loads(acc)
        except tomllib.TOMLDecodeError:
            continue
        return j + 1
    return None


class _Block:
    """One table's lines: its header line (``None`` for the top of the file)
    up to the next active header. Leading prose for the *next* section sits at
    the end of the previous block, as it does in the text."""

    def __init__(self, header: str | None, start: int) -> None:
        self.header = header
        self.start = start
        self.end = start
        # key -> (start, end) of its active line(s), in file order
        self.keys: dict[str, tuple[int, int]] = {}
        # key -> (start, end) of its first pure commented example
        self.examples: dict[str, tuple[int, int]] = {}
        self.last_key_end: int | None = None

    @property
    def is_aot(self) -> bool:
        return bool(self.header and self.header.startswith("[["))

    @property
    def body_end(self) -> int:
        """Where content belonging to this table ends: after its last key,
        else after its header (or the file's first line for the preamble)."""
        if self.last_key_end is not None:
            return self.last_key_end
        return self.start + 1 if self.header is not None else self.end


def _blocks(lines: list[str]) -> list[_Block]:
    """Split a TOML text into table blocks, skipping over multi-line values so
    a line inside an array is never read as a header."""
    blocks = [_Block(None, 0)]
    i = 0
    while i < len(lines):
        line = lines[i]
        if m := _HEADER_RE.match(line):
            blocks[-1].end = i
            blocks.append(_Block(re.sub(r"\s+", "", m.group(1)), i))
            i += 1
            continue
        cur = blocks[-1]
        if (m := _KEY_RE.match(line)) and (end := _value_end(lines, i, False)):
            cur.keys.setdefault(_key_name(m.group(1)), (i, end))
            cur.last_key_end = end
            i = end
            continue
        if (m := _EXAMPLE_RE.match(line)) and (end := _value_end(lines, i, True)):
            cur.examples.setdefault(_key_name(m.group(1)), (i, end))
            # Skip the whole example, so a multi-line example's continuation
            # lines are never read as examples of their own.
            i = end
            continue
        i += 1
    blocks[-1].end = len(lines)
    return blocks


def _adopted_example_lines(shipped_text: str, live_text: str) -> set[int]:
    """Shipped line numbers of commented examples the live file has adopted.

    A ``#key = value`` example documents a setting; the value is a placeholder.
    When the live file sets that key, at any value, in the same table, the
    example has been taken up and its lines are not drift (4.0.1-B17: before,
    only an identical active line counted, so a key set to your own value
    spilled a ``.sfnew`` on every sync, however carefully you merged).
    """
    live = {b.header: set(b.keys) for b in _blocks(live_text.splitlines())
            if not b.is_aot}
    skip: set[int] = set()
    for b in _blocks(shipped_text.splitlines()):
        if b.is_aot:
            continue
        for key, (s, e) in b.examples.items():
            if key in live.get(b.header, ()):
                skip.update(range(s, e))
    return skip


def _drift(shipped_text: str, merged_text: str) -> set[str]:
    """Comment lines in shipped the live file lacks, after the key merge."""
    skip = _adopted_example_lines(shipped_text, merged_text)
    kept = "\n".join(line for n, line in enumerate(shipped_text.splitlines())
                     if n not in skip)
    return (_comment_signature(kept)
            - _comment_signature(merged_text)
            - _active_signature(merged_text))


def _own_leading_comments(lines: list[str], block: _Block,
                          shipped_sig: set[str]) -> list[str]:
    """Comment lines at the tail of ``block`` that you wrote, not shipped prose.

    They lead the section after the block (``# my lib32 profile`` above
    ``[profiles.lib32]``), so they travel with a section only you have.
    """
    tail = lines[block.body_end:block.end]
    own: list[str] = []
    for line in reversed(tail):
        stripped = line.strip()
        if not stripped:
            if own:
                break
            continue
        if not stripped.startswith("#"):
            break
        if stripped.lstrip("#").strip() in shipped_sig:
            break
        own.append(line)
    return list(reversed(own))


def premerge(shipped_text: str, live_text: str) -> str:
    """The shipped file's layout and comments, carrying the live file's values.

    This is what the ``.sfnew`` companion holds (4.0.1-B17), so a diff against
    the live file shows only comment drift:

    * an active shipped key takes the live file's line(s) for it, verbatim;
    * a commented shipped example of a key the live file sets is replaced by
      the live line(s) (the first such example in the table);
    * a key only the live file has goes after the table's last key;
    * a table only the live file has goes after its nearest live predecessor
      the companion already holds, with the comments you wrote above it;
    * arrays of tables (``[[rules]]``) are yours: they go after the last
      shipped commented example of the same name (``#[[rules]]``), else after
      their predecessor like a table.

    Before, the companion was the shipped file verbatim, so the diff mixed
    comment drift with every value you had changed and every section only you
    had, all shown as hunks to take.
    """
    s_lines = shipped_text.splitlines()
    l_lines = live_text.splitlines()
    s_blocks = _blocks(s_lines)
    l_blocks = _blocks(l_lines)
    shipped_sig = _comment_signature(shipped_text)
    live_tables = {b.header: b for b in l_blocks if not b.is_aot}
    s_headers = {b.header for b in s_blocks if not b.is_aot}

    def span(b: _Block, key: str) -> list[str]:
        s, e = b.keys[key]
        return l_lines[s:e]

    # inserts[p]: chunks emitted just before shipped line p (p == len → EOF)
    inserts: dict[int, list[list[str]]] = {}

    def insert(p: int, chunk: list[str]) -> None:
        inserts.setdefault(p, []).append(chunk)

    # Where a shared table's content ends in the companion: after its last
    # key, including an example the live value replaces, so nothing inserted
    # there lands above a value that belongs to the table.
    content_end: dict[str | None, int] = {}
    for sb in s_blocks:
        lb = live_tables.get(sb.header)
        end = sb.body_end
        if lb is not None and not sb.is_aot:
            end = max([end, *(e for k, (_s, e) in sb.examples.items()
                               if k in lb.keys and k not in sb.keys)])
        content_end[sb.header] = end

    # Keys only the live file has, per shared table.
    for sb in s_blocks:
        lb = live_tables.get(sb.header)
        if sb.is_aot or lb is None:
            continue
        extras = [k for k in lb.keys if k not in sb.keys and k not in sb.examples]
        if extras:
            insert(content_end[sb.header],
                   [ln for k in extras for ln in span(lb, k)])

    # Sections only the live file has.
    aot_anchor: dict[str, int] = {}
    for n, line in enumerate(s_lines):
        if m := _COMMENTED_HEADER_RE.match(line):
            hdr = re.sub(r"\s+", "", m.group(1))
            if hdr.startswith("[["):
                end = n + 1
                while end < len(s_lines) and s_lines[end].strip():
                    end += 1
                aot_anchor[hdr] = end
    anchor_pos = content_end[None]
    for i, lb in enumerate(l_blocks):
        if lb.header is None:
            continue
        if not lb.is_aot and lb.header in s_headers:
            anchor_pos = content_end[lb.header]
            continue
        own = _own_leading_comments(l_lines, l_blocks[i - 1], shipped_sig)
        body = l_lines[lb.start:lb.body_end]
        chunk = ["", *own, *body]
        pos = aot_anchor.get(lb.header, anchor_pos) if lb.is_aot else anchor_pos
        insert(pos, chunk)

    out: list[str] = []

    def flush(p: int) -> None:
        chunks = inserts.get(p, [])
        for chunk in chunks:
            out.extend(chunk)
        # Keep one blank line between an inserted section and what follows.
        section = any(_HEADER_RE.match(ln) for ch in chunks for ln in ch)
        if section and p < len(s_lines) and s_lines[p].strip():
            out.append("")

    replaced: dict[tuple[str | None, int], tuple[int, list[str]]] = {}
    for sb in s_blocks:
        lb = live_tables.get(sb.header)
        if sb.is_aot or lb is None:
            continue
        for key, (s, e) in sb.keys.items():
            if key in lb.keys:
                replaced[(sb.header, s)] = (e, span(lb, key))
        for key, (s, e) in sb.examples.items():
            if key in lb.keys and key not in sb.keys:
                replaced[(sb.header, s)] = (e, span(lb, key))

    for sb in s_blocks:
        n = sb.start
        while n < sb.end:
            flush(n)
            if (hit := replaced.get((sb.header, n))) is not None:
                end, new = hit
                out.extend(new)
                # Inserts landing inside a replaced multi-line span move to
                # its end, so nothing is lost.
                for p in range(n + 1, end):
                    if p in inserts:
                        inserts.setdefault(end, [])[:0] = inserts.pop(p)
                n = end
                continue
            out.append(s_lines[n])
            n += 1
    flush(len(s_lines))

    text = "\n".join(out)
    if shipped_text.endswith("\n"):
        text += "\n"
    return text


def _first_section_index(body) -> int:
    """Index of the first table/AoT header in a container body (or len)."""
    for i, (key, item) in enumerate(body):
        if key is not None and _is_section(item):
            return i
    return len(body)


def _splice_after(dst, anchor: str | None, run: list) -> None:
    """Insert a trivia+item ``run`` into ``dst.body`` just after ``anchor``.

    ``anchor`` is a top-level key name already in ``dst``; ``None`` (or a name
    that has since vanished) appends at EOF. Insertion lands immediately after
    the anchor's own entry — i.e. *before* any standalone comment run that
    tomlkit holds for the following table, so those comments stay attached to
    the table they document. Blank-line padding is added only where the
    neighbouring entry isn't already whitespace, keeping the write idempotent.
    """
    idx = len(dst.body)
    if anchor is not None:
        for i, (key, _) in enumerate(dst.body):
            if key is not None and key.key == anchor:
                idx = i + 1
                break

    block = list(run)
    if idx > 0 and not isinstance(dst.body[idx - 1][1], Whitespace):
        block = [(None, Whitespace("\n"))] + block
    if (idx < len(dst.body)
            and not isinstance(dst.body[idx][1], Whitespace)
            and not isinstance(block[-1][1], Whitespace)):
        block = block + [(None, Whitespace("\n"))]
    dst.body[idx:idx] = block


def merge_container(src, dst, prefix: str = "") -> list[str]:
    """Add-only merge of src into dst (both tomlkit Containers).

    Returns the dotted paths of everything injected. Existing dst keys are
    never overwritten; tables present in both are recursed into. Bare keys are
    spliced *before* the first table (TOML requires bare keys to precede table
    headers, else they would be absorbed into the preceding table on reparse);
    a new table is spliced **after its shipped-order predecessor** in dst, so the
    live file keeps shipped section order. Leading comment/whitespace runs travel
    with the item they precede.

    Order matters even though TOML itself ignores it (3.1.0-B9): appending new
    tables at EOF silently reorders the live file relative to shipped, and the
    ``.sfnew`` adoption step is a line-based diff. A relocated section renders
    there as a deletion in one hunk and an addition far away in another, reading
    as "this section is missing from the shipped file" and inviting the operator
    to hand-merge a section that was never actually gone.
    """
    added: list[str] = []
    dst_keys = {key.key for key, _ in dst.body if key is not None}
    pending: list = []      # contiguous (None, Comment/Whitespace) run
    bare_block: list = []   # trivia+item runs to splice before first table
    # (anchor-name, trivia+item run) pairs; anchor is the nearest *preceding*
    # shipped section that dst actually has, so a live file whose sections were
    # already reordered still gets a real neighbour to splice against. None
    # means "no such predecessor" → append at EOF.
    sect_runs: list[tuple[str | None, list]] = []
    anchor: str | None = None

    for key, item in src.body:
        if key is None:
            pending.append((key, item))
            continue
        name = key.key
        if name not in dst_keys:
            run = list(pending) + [(key, item)]
            if _is_section(item):
                sect_runs.append((anchor, run))
                # A just-inserted table anchors whatever shipped section follows
                # it, keeping a run of consecutive new tables in shipped order.
                dst_keys.add(name)
                anchor = name
            else:
                bare_block.extend(run)
            added.append(prefix + name)
        else:
            if _is_section(item):
                anchor = name
            if isinstance(item, Table) and not isinstance(item, AoT):
                dst_item = dst[name]
                if isinstance(dst_item, Table):
                    added += merge_container(item.value, dst_item.value,
                                             prefix + name + ".")
        # ``pending`` is the comment/whitespace run that preceded this key. For a
        # *new* key it was consumed above (its leading comments travel with it).
        # For an *existing* key/table it is intentionally not spliced in-place —
        # locating the right insertion point idempotently is fragile, and any
        # such comment-only drift (incl. before an existing table) is surfaced
        # comprehensively by the ``.sfnew`` companion in ``sync_file``.
        pending = []

    if bare_block:
        idx = _first_section_index(dst.body)
        block = list(bare_block)
        if idx > 0 and not isinstance(dst.body[idx - 1][1], Whitespace):
            block = [(None, Whitespace("\n"))] + block
        if idx < len(dst.body) and not isinstance(dst.body[idx][1], Whitespace):
            block = block + [(None, Whitespace("\n"))]
        dst.body[idx:idx] = block
    for anchor_name, run in sect_runs:
        _splice_after(dst, anchor_name, run)
    return added


def _companion_text(shipped_text: str, live_text: str, stale: bool) -> str:
    """Text of the ``.sfnew``: the shipped file carrying the live values.

    Falls back to the shipped file verbatim when the live structure was misread
    (a commented-out shipped header: the operator needs the shipped layout), or
    when the pre-merge does not parse to exactly what the live file parses to,
    the guarantee that makes taking the companion's side of every hunk safe.
    """
    if stale:
        return shipped_text
    text = premerge(shipped_text, live_text)
    try:
        if tomllib.loads(text) == tomllib.loads(live_text):
            return text
    except tomllib.TOMLDecodeError:
        pass
    return shipped_text


def sync_file(shipped: Path, target: Path,
              dry_run: bool) -> tuple[str, list[str], Path | None]:
    """Sync one shipped file into target.

    Returns ``(status, added-paths, sfnew_path)``. ``status`` is one of
    ``created`` / ``updated`` / ``up to date``. ``sfnew_path`` is the path of a
    written ``<name>.sfnew`` companion (or ``None``): the key-anchored merge can
    only inject active keys (and their leading comments), so when the shipped
    file carries documentation comments or commented-out example settings the
    live file still lacks after the merge, a companion is dropped beside the
    target — pacnew-style — for the operator to diff and adopt
    (:func:`_companion_text`). A commented example whose key the live file sets
    in the same table counts as adopted, not missing, and does not spill.
    """
    if not target.exists():
        if not dry_run:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(shipped, target)
        return ("created", [], None)

    shipped_text = shipped.read_text(encoding="utf-8")
    live_text = target.read_text(encoding="utf-8")

    # Detected on the *pre-merge* text: a header active in shipped but only
    # present commented out in live means tomlkit reads the keys beneath it as
    # belonging to the previous table (or to the top level). The merge would
    # then see the table as absent and append a second, shipped-default copy of
    # it — which does not overwrite the operator's line textually but silently
    # supersedes it, breaking this tool's never-overwrite guarantee. An add-only
    # merge cannot be performed safely on a file whose structure it has misread,
    # so skip the write entirely and surface the drift via .sfnew instead.
    stale_headers = _headers_commented_out_in_live(shipped_text, live_text)

    src = tomlkit.parse(shipped_text)
    dst = tomlkit.parse(live_text)
    added = merge_container(src, dst)
    merged_text = tomlkit.dumps(dst)
    if stale_headers:
        added = []
        merged_text = live_text
    elif added and not dry_run:
        target.write_text(merged_text, encoding="utf-8")

    # Comment/example drift the key-merge cannot carry → .sfnew companion.
    # Compared against the *post-merge* text so newly-injected keys' comments
    # don't count as missing; a commented example whose key the live file sets
    # (at any value, same table) or an identical active line is adopted, not
    # drift (4.0.1-B17).
    sfnew_path = target.with_name(target.name + ".sfnew")
    missing_comments = _drift(shipped_text, merged_text)

    sfnew_written: Path | None = None
    if missing_comments or stale_headers:
        sfnew_written = sfnew_path
        if not dry_run:
            sfnew_path.write_text(_companion_text(shipped_text, merged_text,
                                                  stale=bool(stale_headers)),
                                  encoding="utf-8")
    elif sfnew_path.exists() and not dry_run:
        # Drift resolved (operator adopted the comments) — clean up the stale
        # companion so the dir doesn't accumulate orphaned .sfnew files.
        sfnew_path.unlink()

    if stale_headers:
        status = "needs merge"
    elif added:
        status = "updated"
    else:
        status = "up to date"
    return (status, added, sfnew_written)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--target", type=Path, default=None,
                    help="live config dir (default: $SYSFORGE_CONFIG_DIR, "
                         "else /etc/sysforge)")
    ap.add_argument("--dry-run", action="store_true",
                    help="report changes without writing")
    args = ap.parse_args(argv)

    target_dir = (args.target or _default_target()).expanduser()
    if not SHIPPED_DIR.is_dir():
        print(f"error: shipped dir not found: {SHIPPED_DIR}", file=sys.stderr)
        return 2

    tag = " (dry-run)" if args.dry_run else ""
    print(f"sync-config{tag}: {SHIPPED_DIR}  ->  {target_dir}")

    changed = 0
    sfnew_count = 0
    wrote = "would write" if args.dry_run else "wrote"
    for shipped in sorted(SHIPPED_DIR.glob("*.toml")):
        if shipped.name in SKIP:
            continue
        target = target_dir / shipped.name
        status, added, sfnew = sync_file(shipped, target, args.dry_run)
        if sfnew is not None:
            sfnew_count += 1
        if status == "needs merge":
            # Structural drift: a section header live in shipped is commented
            # out here, so the keys under it are read as belonging elsewhere.
            # Merging would inject a duplicate table carrying shipped defaults,
            # so the write was skipped — this needs the operator's eyes.
            print(f"  {shipped.name}: NEEDS MERGE — a section header is commented "
                  f"out; settings under it are inert")
            if sfnew is not None:
                print(f"      ~ merge skipped to avoid overriding your values — "
                      f"{wrote} {sfnew.name}")
                print("      ~ resolve with: sysforge config merge")
            continue
        if status == "up to date":
            note = (f": comments/examples differ — {wrote} {sfnew.name}"
                    if sfnew is not None else "")
            print(f"  {shipped.name}: up to date{note}")
            continue
        changed += 1
        if status == "created":
            print(f"  {shipped.name}: created (copied wholesale)")
            continue
        print(f"  {shipped.name}: +{len(added)} added")
        for path in added:
            print(f"      + {path}")
        if sfnew is not None:
            print(f"      ~ comments/examples differ — {wrote} {sfnew.name}")

    verb = "would update" if args.dry_run else "updated"
    print(f"-> {changed} file(s) {verb}, your values preserved")
    if sfnew_count:
        print(f"-> {sfnew_count} .sfnew companion(s) {wrote} for comment/example "
              "drift — diff & adopt manually")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

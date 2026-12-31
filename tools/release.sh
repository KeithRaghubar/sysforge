#!/usr/bin/env bash
# tools/release.sh — automated sysforge release
#
# Usage:
#   bash tools/release.sh --bump=<major|minor|patch> [--skip-chroot] [--dry-run]
#   bash tools/release.sh --resume [--skip-chroot] [--dry-run]
#
# Driven by `make release-major | release-minor | release-patch`.
#
# Phase 1: switch to release/vNEW (or stay on it, when the release-notes skill
#          cut it from main with the reconciled notes as its first commit),
#          bump versions across files, regen uv.lock + man, single commit, tag.
# Phase 2: pause for `git push -u origin release/vNEW && git push origin vNEW`.
# Phase 3: fetch sha256, update PKGBUILD, chroot validate, regen .SRCINFOs,
#          second commit (PKGBUILD only — .SRCINFOs are gitignored).
# Phase 4: point at the post-release manual steps (docs/RELEASE-CHECKLIST.md Stage 7):
#          push the branch, open the release PR, merge it with a merge commit.
#
# The release never pushes to main: the main ruleset requires a PR. The PR must
# be merged with a merge commit, not squashed, so the signed tagged commit stays
# in main's history (`git describe` in PKGBUILD-git and --resume both rely on it).
#
# If interrupted between phases, re-run the same command. Resume is detected
# automatically when the local tag for the current pyproject.toml version
# already exists at HEAD. When a failure *after* the tag needed fix commits on
# top of the release commit (so the tag is no longer at HEAD), auto-detection
# cannot fire — pass --resume explicitly to re-enter at Phase 3 for the
# current version (the tag must be an ancestor of a clean HEAD).
#
# Env:
#   SYSFORGE_CHROOT — override chroot root (default /var/lib/archbuild/extra-x86_64)

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT"

# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

BUMP=""
DRY_RUN=0
SKIP_CHROOT=0
RESUME_REQ=0

usage() {
    cat <<EOF
Usage: bash tools/release.sh --bump=<major|minor|patch> [--skip-chroot] [--dry-run]
       bash tools/release.sh --resume [--skip-chroot] [--dry-run]

Required (exactly one):
  --bump=major   X.Y.Z -> (X+1).0.0
  --bump=minor   X.Y.Z -> X.(Y+1).0
  --bump=patch   X.Y.Z -> X.Y.(Z+1)
  --resume       Finish the in-flight release for the *current* pyproject.toml
                 version: no bump, re-enter at Phase 3 (sha256/chroot/.SRCINFO).
                 For when a post-tag failure needed fix commits on top of the
                 release commit; requires tag v<current> to be an ancestor of
                 a clean HEAD on branch release/v<current>.

Options:
  --skip-chroot  Skip clean-chroot validation (only for iterating on this script).
  --dry-run      Walk through every step without writing files, committing,
                 hitting the network, or running the chroot build. Implies
                 --skip-chroot.
EOF
}

for arg in "$@"; do
    case "$arg" in
        --bump=major|--bump=minor|--bump=patch) BUMP="${arg#--bump=}" ;;
        --resume)      RESUME_REQ=1 ;;
        --skip-chroot) SKIP_CHROOT=1 ;;
        --dry-run)     DRY_RUN=1; SKIP_CHROOT=1 ;;
        -h|--help)     usage; exit 0 ;;
        *) echo "ERROR: unknown argument: $arg" >&2; usage >&2; exit 2 ;;
    esac
done

if [[ "$RESUME_REQ" -eq 1 && -n "$BUMP" ]]; then
    echo "ERROR: --resume finishes the current version; it cannot be combined with --bump" >&2
    usage >&2
    exit 2
fi
if [[ "$RESUME_REQ" -eq 0 && -z "$BUMP" ]]; then
    echo "ERROR: --bump=<major|minor|patch> (or --resume) is required" >&2
    usage >&2
    exit 2
fi

CHROOT_ROOT="${SYSFORGE_CHROOT:-/var/lib/archbuild/extra-x86_64}"

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

bump_version() {
    local cur="$1" kind="$2"
    local x y z
    IFS='.' read -r x y z <<<"$cur"
    case "$kind" in
        major) echo "$((x+1)).0.0" ;;
        minor) echo "$x.$((y+1)).0" ;;
        patch) echo "$x.$y.$((z+1))" ;;
        *) echo "ERROR: bad bump kind: $kind" >&2; exit 2 ;;
    esac
}

read_pyproject_version() {
    python3 -c "
import tomllib
with open('pyproject.toml', 'rb') as f:
    d = tomllib.load(f)
print(d['project']['version'])
"
}

regex_escape() {
    # Escape dots and slashes for use in a sed regex.
    printf '%s' "$1" | sed 's/[.\/]/\\&/g'
}

# PKGBUILD with its sha256sums array (one or more lines) removed. Phase 3
# rewrites only that array, so comparing two PKGBUILDs through this tells a
# half-finished Phase 3 apart from any other edit.
pkgbuild_sans_sha256sums() {
    awk '/^sha256sums=/ { s = 1 } s { if ($0 ~ /\)[[:space:]]*$/) s = 0; next } { print }'
}

chroot_build() {
    local pkgbuild_src="$1" label="$2"
    local scratch
    scratch=$(mktemp -d)
    cp "$pkgbuild_src" "$scratch/PKGBUILD"
    # install= scriptlet must sit beside the PKGBUILD or makepkg refuses to run.
    cp sysforge.install "$scratch/"
    echo "    building $label in $CHROOT_ROOT (scratch: $scratch)"
    (cd "$scratch" && PKGDEST="$scratch" SRCPKGDEST="$scratch" LOGDEST="$scratch" \
        makechrootpkg -c -u -r "$CHROOT_ROOT")
    if ! compgen -G "$scratch"/*.pkg.tar.zst > /dev/null; then
        echo "ERROR: chroot build of $label produced no package" >&2
        rm -rf "$scratch"
        exit 1
    fi
    rm -rf "$scratch"
    echo "    $label: chroot build OK"
}

# ---------------------------------------------------------------------------
# Phase 0a: read current version, decide fresh vs resume
# ---------------------------------------------------------------------------

CUR="$(read_pyproject_version)"
RESUME=0

if [[ "$RESUME_REQ" -eq 1 ]]; then
    # Explicit resume (2.0.0-B1): finish the current version even when fix
    # commits landed on top of the release commit, so the tag is no longer at
    # HEAD. An *ancestor* check alone can't drive auto-detection (every
    # completed release's tag is also an ancestor of HEAD), hence the flag.
    NEW="$CUR"
    TAG="v$NEW"
    if ! git rev-parse --quiet --verify "$TAG" >/dev/null 2>&1; then
        echo "ERROR: --resume: tag $TAG (current pyproject.toml version) does not exist —" >&2
        echo "       nothing to resume; Phase 1 has not run for v$CUR." >&2
        exit 1
    fi
    if ! git merge-base --is-ancestor "$TAG^{commit}" HEAD; then
        echo "ERROR: --resume: tag $TAG is not an ancestor of HEAD —" >&2
        echo "       HEAD does not contain the v$CUR release commit." >&2
        exit 1
    fi
    RESUME=1
else
    NEW="$(bump_version "$CUR" "$BUMP")"
    TAG="v$NEW"

    # If a local tag for the *current* pyproject.toml version points to HEAD,
    # Phase 1 has already run (this is a resume after a Ctrl-C at Phase 2).
    if git rev-parse --quiet --verify "v$CUR" >/dev/null 2>&1; then
        # Resolve through the tag object to the commit ("^{commit}") — a signed/
        # annotated tag is its own object, so a bare `git rev-parse v$CUR` would
        # return the tag SHA (never == HEAD) and silently defeat resume.
        if [[ "$(git rev-parse "v$CUR^{commit}")" == "$(git rev-parse HEAD)" ]]; then
            RESUME=1
            NEW="$CUR"
            TAG="v$NEW"
        fi
    fi
fi

# Every release is cut on its own branch: the main ruleset requires a PR, so
# main is never pushed directly. Phase 1 creates it; a resume must be on it.
RELEASE_BRANCH="release/$TAG"
# 1 = Phase 1 cuts RELEASE_BRANCH from main; 0 = the release-notes skill
# already cut it (preflight_fresh decides).
CUT_BRANCH=1

# ---------------------------------------------------------------------------
# In-flight failure advisory
# ---------------------------------------------------------------------------
# Once the signed tag exists (a --resume run, an auto-detected resume, or the
# moment Phase 1 tags in a fresh run) the release is IN-FLIGHT: the bump,
# commit, and tag are already in place and possibly pushed/published. A failure
# past that point — most commonly a transient network drop fetching the
# tarball/.asc, or a chroot flake — is recoverable via `make release-resume`,
# not a from-scratch redo. Reframe it so `make`'s bare "Error 255" doesn't read
# as a legitimate, unrecoverable failure. Pre-tag failures keep RESUMABLE=0 and
# fall through to a plain non-zero exit (there's nothing tagged to resume).
RESUMABLE=$RESUME

on_error() {
    local rc=$?
    trap - ERR
    if [[ "$RESUMABLE" -eq 1 && "$DRY_RUN" -eq 0 ]]; then
        cat >&2 <<EOF

==> release INTERRUPTED (exit $rc) — but $TAG is already tagged, so this is an
    in-flight release, not a from-scratch failure. The version bump, release
    commit, and signed tag $TAG are in place (and may already be pushed and/or
    published to GitHub). This is usually transient — a network drop fetching
    the tarball/.asc, or a clean-chroot flake — and does NOT need to be redone.

    Fix any obvious cause (e.g. wait for connectivity) and re-run:

        make release-resume

    It is idempotent: it re-enters at Phase 3 (sha256, chroot validation,
    .SRCINFO, final commit) and skips whatever already succeeded.
EOF
    fi
    exit "$rc"
}
trap on_error ERR

# ---------------------------------------------------------------------------
# Phase 0b: pre-flight
# ---------------------------------------------------------------------------

preflight_common() {
    local want="$1" allow_sha256="${2:-0}" branch
    branch="$(git rev-parse --abbrev-ref HEAD)"
    if [[ "$branch" != "$want" ]]; then
        echo "ERROR: not on $want (currently on '$branch')" >&2
        exit 1
    fi
    if [[ "$allow_sha256" -eq 1 ]]; then
        # A resume after a Phase 3 failure finds PKGBUILD's sha256sums already
        # rewritten; Phase 3 rewrites them again, so that edit (and only that
        # edit) is not a dirty tree.
        if ! git diff --quiet -- . ':(exclude)PKGBUILD' || ! git diff --cached --quiet \
            || [[ "$(git show HEAD:PKGBUILD | pkgbuild_sans_sha256sums)" \
                  != "$(pkgbuild_sans_sha256sums < PKGBUILD)" ]]; then
            echo "ERROR: working tree not clean (beyond PKGBUILD sha256sums). Commit or stash first." >&2
            exit 1
        fi
    elif ! git diff --quiet || ! git diff --cached --quiet; then
        echo "ERROR: working tree not clean. Commit or stash first." >&2
        exit 1
    fi
    if [[ "$SKIP_CHROOT" -eq 0 ]]; then
        if ! command -v makechrootpkg >/dev/null 2>&1; then
            echo "ERROR: makechrootpkg not found. Install: sudo pacman -S --needed devtools" >&2
            exit 1
        fi
        if [[ ! -d "$CHROOT_ROOT/root" ]]; then
            echo "ERROR: chroot $CHROOT_ROOT/root missing. Create it once:" >&2
            echo "  sudo mkarchroot $CHROOT_ROOT/root base-devel" >&2
            exit 1
        fi
    fi
    # Signing preflight — every release tag, commit, and tarball is GPG-signed,
    # and the published PKGBUILD verifies that signature via validpgpkeys. Fail
    # before any file is rewritten if the key is not usable, so we can never cut
    # an *unsigned* release. (Skipped on --dry-run: no commit/tag/sign happens.)
    if [[ "$DRY_RUN" -eq 0 ]]; then
        local signingkey
        signingkey="$(git config --get user.signingkey || true)"
        if [[ -z "$signingkey" ]]; then
            echo "ERROR: git user.signingkey is unset — release tags/commits must be signed." >&2
            echo "       Set it once: git config --global user.signingkey <KEYID>" >&2
            exit 1
        fi
        if [[ "$(git config --get commit.gpgsign || true)" != "true" ]]; then
            echo "ERROR: git commit.gpgsign is not 'true' — the release commits would be unsigned." >&2
            echo "       Enable it: git config --global commit.gpgsign true" >&2
            exit 1
        fi
        if ! gpg --list-secret-keys "$signingkey" >/dev/null 2>&1; then
            echo "ERROR: no usable GPG secret key for '$signingkey' (git user.signingkey)." >&2
            echo "       Verify with: gpg --list-secret-keys $signingkey" >&2
            exit 1
        fi
    fi
}

preflight_fresh() {
    # A fresh release starts either on main (Phase 1 cuts the release branch)
    # or on the release branch the release-notes skill cut, whose only commits
    # reconcile the notes accumulator (4.0.0-DEV12). Anything else on that
    # branch would ship in the release PR without its own review.
    local branch notes="docs/release-notes/unreleased.md"
    local -a stray
    branch="$(git rev-parse --abbrev-ref HEAD)"
    if [[ "$branch" == "$RELEASE_BRANCH" ]]; then
        preflight_common "$RELEASE_BRANCH"
        if ! git merge-base --is-ancestor main HEAD; then
            echo "ERROR: $RELEASE_BRANCH does not contain main. Re-cut it from an up-to-date main." >&2
            exit 1
        fi
        mapfile -t stray < <(git diff --name-only main...HEAD -- . ":(exclude)$notes")
        if [[ "${#stray[@]}" -gt 0 ]]; then
            echo "ERROR: $RELEASE_BRANCH changes files other than $notes:" >&2
            printf '         %s\n' "${stray[@]}" >&2
            echo "       Land those through their own PR; the release branch carries only the notes." >&2
            exit 1
        fi
        CUT_BRANCH=0
    elif [[ "$branch" == "main" ]]; then
        preflight_common main
        if git rev-parse --quiet --verify "refs/heads/$RELEASE_BRANCH" >/dev/null 2>&1; then
            echo "ERROR: branch $RELEASE_BRANCH already exists locally" >&2
            exit 1
        fi
        CUT_BRANCH=1
    else
        echo "ERROR: not on main or $RELEASE_BRANCH (currently on '$branch')" >&2
        exit 1
    fi
    if git rev-parse --quiet --verify "$TAG" >/dev/null 2>&1; then
        echo "ERROR: tag $TAG already exists locally" >&2
        exit 1
    fi
    # Fetch latest tags from origin so the duplicate-on-remote check is honest.
    git fetch --tags origin >/dev/null 2>&1 || true
    if grep -q "refs/tags/$TAG$" < <(git ls-remote --tags origin "refs/tags/$TAG" 2>/dev/null); then
        echo "ERROR: tag $TAG already exists on origin" >&2
        exit 1
    fi
    # Signing trust-anchor gate. The stable PKGBUILD must carry the real
    # maintainer key fingerprint (not the shipped sentinel) so installers can
    # verify the release signature this run uploads.
    if grep -q "REPLACE_WITH_MAINTAINER_KEY_FINGERPRINT" PKGBUILD; then
        echo "ERROR: PKGBUILD validpgpkeys still holds the placeholder sentinel." >&2
        echo "       Replace it with your key fingerprint: gpg --fingerprint" >&2
        exit 1
    fi
    # Release-notes gate. Notes are authored incrementally in the running
    # accumulator (docs/release-notes/unreleased.md); Phase 1 renames it to
    # $TAG.md, stamps the title, and reseeds a fresh accumulator. Require the
    # accumulator to exist and hold at least one authored Keep a Changelog
    # section — otherwise the release would ship empty notes.
    if [[ ! -f "docs/release-notes/unreleased.md" ]]; then
        echo "ERROR: docs/release-notes/unreleased.md is missing." >&2
        echo "       It is the running accumulator — restore it (git checkout) or reseed it." >&2
        exit 1
    fi
    if ! grep -q '^## ' "docs/release-notes/unreleased.md"; then
        echo "ERROR: docs/release-notes/unreleased.md has no authored entries." >&2
        echo "       Landing commits should append entries as items ship; run /release-notes" >&2
        echo "       to reconcile/lint the accumulator before releasing." >&2
        exit 1
    fi
    # SemVer impact gate (standards row 3): the accumulator declares what this
    # release must be, and --bump must not be weaker. Always prints the derived
    # value and the evidence for it, so the inference is auditable — a breaking
    # `Changed` entry that forgot its **Breaking:** marker reads as a weaker
    # bump, and printing the evidence is how a human catches that.
    echo "==> SemVer impact:"
    if ! make --no-print-directory check-bump BUMP="$BUMP"; then
        echo "ERROR: the SemVer impact check failed — see the output above." >&2
        echo "       Either bump harder, or fix the accumulator if an entry is miscategorised." >&2
        exit 1
    fi
    # Static-analysis gates (3.2.0-STD1). `make pre-release` is advisory, so a
    # check only it runs is a check a tag can ship without: v3.2.0 carried four
    # pyright errors, one a live crash the type-checker had already named.
    # Both are seconds; the full test suite stays in the heavier tier. The
    # `release_gates` standards group (row 27) keeps this set equal to
    # pre-release's.
    if ! make --no-print-directory lint >&2; then
        echo "ERROR: lint failed — fix the findings above and re-run." >&2
        exit 1
    fi
    if ! make --no-print-directory typecheck >&2; then
        echo "ERROR: typecheck (pyright) failed — fix the errors above and re-run." >&2
        exit 1
    fi
    # Shipped-file consistency gate. Validates every shipped TOML schema,
    # PKGBUILD install graph, hook->helper parity, completions<->CLI parity,
    # version markers (subsumes the prior README/DESIGN grep checks), and
    # man-page freshness. Hard fail — nothing in Phase 1 rewrites a file
    # unless this passes.
    if ! make --no-print-directory check-shipped >&2; then
        echo "ERROR: shipped-file checks failed — fix the findings above and re-run." >&2
        exit 1
    fi
    # De-personalization gate. Fails if personal identity/path tokens leak into
    # the published surface (docs, source comments, shipped configs). Legitimate
    # attribution (copyright/maintainer/--author) is allowed.
    if ! make --no-print-directory check-personal >&2; then
        echo "ERROR: de-personalization checks failed — fix the findings above and re-run." >&2
        exit 1
    fi
    # DESIGN.md drift gate. DESIGN.md is generated from docs/design/; fail if the
    # committed copy is stale (mirrors the manpage freshness check).
    if ! make --no-print-directory check-design >&2; then
        echo "ERROR: DESIGN.md is stale — run 'make design' and commit the result." >&2
        exit 1
    fi
    # ROADMAP.md summary-table drift gate. The Planned table is generated from each
    # entry's Priority/Effort tag; fail if the committed table is stale or an entry
    # is untagged (mirrors the DESIGN.md drift gate above).
    if ! make --no-print-directory check-roadmap-table >&2; then
        echo "ERROR: ROADMAP.md table is stale/invalid — run 'make roadmap-table' and commit the result." >&2
        exit 1
    fi
    # Standards-compliance gate. Validates the mechanically-checkable committed
    # standards (XDG/FHS paths, SPDX/REUSE licensing, Keep a Changelog headings,
    # UTF-8 encoding) documented in docs/design/21-standards.md.
    if ! make --no-print-directory check-standards >&2; then
        echo "ERROR: standards checks failed — fix the findings above and re-run." >&2
        exit 1
    fi
    # Surface snapshot gate (3.5.0-DEV18): tests/data/surface.json current, and
    # every surface change since the last commit recorded in the release notes.
    if ! make --no-print-directory check-surface >&2; then
        echo "ERROR: surface snapshot stale or a change unrecorded — see above; 'make surface' regenerates it." >&2
        exit 1
    fi
    # Dead-code gate (4.2.0-DEV10): a top-level name only the tests use. Give one
    # that should stay a reason in tools/dead_code_allow.toml.
    if ! make --no-print-directory check-dead-code >&2; then
        echo "ERROR: unused code: remove the names above, or allow them with a reason." >&2
        exit 1
    fi
    # Version-relative rules need the version being released, which `make
    # check-standards` cannot know (it runs before the bump). Re-run the two
    # version-aware groups against $NEW: R3 (a declared removal still present)
    # and R4 (a removal with no `## Removed` entry).
    if ! make --no-print-directory check-standards-at VERSION="$NEW" >&2; then
        echo "ERROR: the version-aware standards check failed — see the output above." >&2
        echo "       See docs/design/21-standards.md rows 3 and 24." >&2
        exit 1
    fi
}

preflight_resume() {
    preflight_common "$RELEASE_BRANCH" 1
}

if [[ "$RESUME" -eq 1 ]]; then
    preflight_resume
else
    preflight_fresh
fi

# ---------------------------------------------------------------------------
# Phase 0c: print summary, prompt for approval
# ---------------------------------------------------------------------------

CHROOT_NOTE=""
if [[ "$SKIP_CHROOT" -eq 1 ]]; then
    CHROOT_NOTE=" — SKIPPED"
fi

if [[ "$RESUME" -eq 1 ]]; then
    cat <<EOF
==> sysforge release: resuming v$NEW (Phase 1 already complete)

Tag $TAG is present on $RELEASE_BRANCH; pyproject.toml + PKGBUILD + docs already bumped.
This run will:

  Phase 2: verify $TAG is on origin (otherwise pause for manual push)
  Phase 3:
    - fetch sha256 from https://github.com/KeithRaghubar/sysforge/archive/$TAG.tar.gz
    - update sha256sums in PKGBUILD
    - clean-chroot validate PKGBUILD and PKGBUILD-git ($CHROOT_ROOT)$CHROOT_NOTE
    - regenerate .SRCINFO and .SRCINFO-git (gitignored — local artifacts for AUR push)
    - git add PKGBUILD; git commit -m "release: $TAG sha256"
  Phase 4: point at the post-release manual steps (RELEASE-CHECKLIST Stage 7:
           push $RELEASE_BRANCH, open the release PR, merge it with a merge commit)
EOF
else
    if [[ "$CUT_BRANCH" -eq 1 ]]; then
        BRANCH_STEP="git switch -c $RELEASE_BRANCH"
    else
        BRANCH_STEP="continue $RELEASE_BRANCH (its release-notes commit is already there)"
    fi
    cat <<EOF
==> sysforge release: $CUR -> $NEW ($BUMP bump, tag $TAG)

Phase 1 — bump, commit, tag:
  - $BRANCH_STEP
  - rewrite pyproject.toml         version $CUR -> $NEW
  - rewrite PKGBUILD               pkgver $CUR -> $NEW
  - rewrite PKGBUILD-git           pkgver $CUR.r0.g0000000 -> $NEW.r0.g0000000
  - rewrite README.md, DESIGN.md   <!--version-->v$NEW<!--/version-->
  - regenerate uv.lock             (uv lock)
  - regenerate man/sysforge.1      (make man)
  - stamp + rename release notes   docs/release-notes/unreleased.md -> $TAG.md (title dated)
  - reseed accumulator             fresh docs/release-notes/unreleased.md
  - git add pyproject.toml PKGBUILD PKGBUILD-git README.md DESIGN.md docs/design/00-header.md uv.lock man/sysforge.1 docs/release-notes/$TAG.md docs/release-notes/unreleased.md
  - git commit -m "release: $TAG"
  - git tag $TAG

Phase 2 — manual push pause:
  - prompts you to run: git push -u origin $RELEASE_BRANCH && git push origin $TAG
  - resumes once $TAG is visible on origin

Phase 3 — post-tag artifacts:
  - fetch sha256 from https://github.com/KeithRaghubar/sysforge/archive/$TAG.tar.gz
  - update sha256sums in PKGBUILD
  - clean-chroot validate PKGBUILD and PKGBUILD-git ($CHROOT_ROOT)$CHROOT_NOTE
  - regenerate .SRCINFO and .SRCINFO-git (gitignored — local artifacts for AUR push)
  - git add PKGBUILD; git commit -m "release: $TAG sha256"

Phase 4 — pointer to the post-release manual steps:
  - print: see docs/RELEASE-CHECKLIST.md "Stage 7" (release PR, merged with a
    merge commit, then both AUR pushes)

EOF
fi

if [[ "$DRY_RUN" -eq 1 ]]; then
    echo "[--dry-run] no actions will be executed; proceeding through walk-through."
fi

read -r -p "Proceed? [y/N]: " ans
case "$ans" in
    y|Y|yes|YES) ;;
    *) echo "Aborted."; exit 0 ;;
esac

# ---------------------------------------------------------------------------
# Phase 1: bump, commit, tag
# ---------------------------------------------------------------------------

if [[ "$RESUME" -eq 0 ]]; then
    echo
    echo "==> Phase 1: bump, commit, tag"

    if [[ "$CUT_BRANCH" -eq 0 ]]; then
        echo "    on $RELEASE_BRANCH (cut by the release-notes skill)"
    elif [[ "$DRY_RUN" -eq 0 ]]; then
        git switch -c "$RELEASE_BRANCH"
    else
        echo "    [dry-run] git switch -c $RELEASE_BRANCH"
    fi

    CUR_RE="$(regex_escape "$CUR")"

    # pyproject.toml
    if [[ "$DRY_RUN" -eq 0 ]]; then
        sed -i -E "s/^version = \"$CUR_RE\"$/version = \"$NEW\"/" pyproject.toml
        if ! grep -q "^version = \"$NEW\"$" pyproject.toml; then
            echo "ERROR: failed to update pyproject.toml version" >&2
            exit 1
        fi
    fi
    echo "    pyproject.toml: version $CUR -> $NEW"

    # PKGBUILD pkgver
    if [[ "$DRY_RUN" -eq 0 ]]; then
        sed -i -E "s/^pkgver=$CUR_RE$/pkgver=$NEW/" PKGBUILD
        if ! grep -q "^pkgver=$NEW$" PKGBUILD; then
            echo "ERROR: failed to update PKGBUILD pkgver" >&2
            exit 1
        fi
    fi
    echo "    PKGBUILD: pkgver $CUR -> $NEW"

    # PKGBUILD-git pkgver — only the leading X.Y.Z portion, suffix preserved.
    if [[ "$DRY_RUN" -eq 0 ]]; then
        sed -i -E "s/^pkgver=$CUR_RE(\\.r[0-9]+\\.g[0-9a-f]+.*)$/pkgver=$NEW\\1/" PKGBUILD-git
        if ! grep -q "^pkgver=$NEW\\." PKGBUILD-git; then
            echo "ERROR: failed to update PKGBUILD-git pkgver" >&2
            exit 1
        fi
    fi
    echo "    PKGBUILD-git: pkgver $CUR -> $NEW (suffix preserved)"

    # README.md and DESIGN.md markers. DESIGN.md is generated from
    # docs/design/, so its marker's *source* (00-header.md) must be rewritten
    # in the same pass — otherwise the next `make design` reverts the marker.
    if [[ "$DRY_RUN" -eq 0 ]]; then
        sed -i -E "s|<!--version-->v[0-9]+\\.[0-9]+\\.[0-9]+<!--/version-->|<!--version-->v$NEW<!--/version-->|g" README.md DESIGN.md docs/design/00-header.md
    fi
    echo "    README.md, DESIGN.md, docs/design/00-header.md: marker token -> v$NEW"

    # uv.lock
    if command -v uv >/dev/null 2>&1; then
        echo "    \$ uv lock"
        if [[ "$DRY_RUN" -eq 0 ]]; then
            uv lock
        fi
    else
        echo "WARN: uv not on PATH — skipping uv.lock regen" >&2
    fi

    # man page
    echo "    \$ make man"
    if [[ "$DRY_RUN" -eq 0 ]]; then
        make man >/dev/null
    fi

    # Release notes: rename the running accumulator to the versioned file, stamp
    # its `# ` title with the version + ISO date, and reseed a fresh accumulator
    # for the next cycle. Notes were authored incrementally into unreleased.md,
    # so nothing is reconstructed here.
    RELEASE_DATE="$(date +%F)"
    if [[ "$DRY_RUN" -eq 0 ]]; then
        git mv "docs/release-notes/unreleased.md" "docs/release-notes/$TAG.md"
        # Rewrite the first `# ` heading to the dated versioned title.
        sed -i -E "0,/^# .*/s//# sysforge $TAG — $RELEASE_DATE/" "docs/release-notes/$TAG.md"
        cat > "docs/release-notes/unreleased.md" <<'UNRELEASED_EOF'
# sysforge (unreleased)

<!--
Running accumulator for the next release. Every landing commit that COMPLETES a
ROADMAP item appends its entry here (in the same commit that drops the item from
ROADMAP.md), under the matching Keep a Changelog section — one of Added, Changed,
Deprecated, Removed, Fixed, Security, in that order. An entry leads with its
roadmap ID, in the same shape ROADMAP.md entries use:

    - **`1.2.0-F35` — <title sentence>.**
      - **Now:** <body>

    ---

    - **`1.2.0-F36` — …

The title states the behaviour AFTER the change, never the defect (rewrite a
bug's ROADMAP title). The body labels each part, so no sentence leaves the reader
guessing whether it describes the old behaviour or the new one:

    - **`1.2.0-B7` — <the behaviour now>.**
      - **Before:** <what it did>.
      - **Now:** <what it does>.

`**Now:**` is required on every entry, `**Before:**` on every `B` entry (and on
any other entry that replaces a behaviour), each as a bullet of its own under the
title; make check-standards enforces both.
Entries are separated by a `---` rule and kept in ascending ID order within each
section. Flag breaking changes with a **Breaking:** prefix opening the body, plus
the migration path. At release time tools/release.sh (Phase 1) renames this file
to vX.Y.Z.md, stamps the `# ` title with the version and date, and reseeds a fresh
accumulator. Run the release-notes skill first to reconcile/lint the entries and
finalize the one-line summary below (drop this comment). Keep a Changelog:
https://keepachangelog.com/en/1.1.0/
-->
UNRELEASED_EOF
    fi
    echo "    release notes: unreleased.md -> $TAG.md (title: sysforge $TAG — $RELEASE_DATE); accumulator reseeded"

    # Commit + tag
    if [[ "$DRY_RUN" -eq 0 ]]; then
        git add pyproject.toml PKGBUILD PKGBUILD-git README.md DESIGN.md docs/design/00-header.md uv.lock man/sysforge.1 "docs/release-notes/$TAG.md" "docs/release-notes/unreleased.md"
        git commit -m "release: $TAG"
        # Signed annotated tag — the release's authenticity anchor. `git tag -v`
        # fails (and aborts the release) if the signature does not verify.
        git tag -s "$TAG" -m "sysforge $TAG"
        git tag -v "$TAG" >/dev/null
        # From here on the release is in-flight: a later failure is resumable
        # via `make release-resume`, so surface that (see on_error) instead of a
        # bare non-zero exit.
        RESUMABLE=1
        echo "    committed: release: $TAG (signed)"
        echo "    tagged:    $TAG (signed, verified)"
    else
        echo "    [dry-run] git mv docs/release-notes/unreleased.md docs/release-notes/$TAG.md (title stamped) + reseed accumulator"
        echo "    [dry-run] git add pyproject.toml PKGBUILD PKGBUILD-git README.md DESIGN.md uv.lock man/sysforge.1 docs/release-notes/$TAG.md docs/release-notes/unreleased.md"
        echo "    [dry-run] git commit -m \"release: $TAG\"  (commit.gpgsign)"
        echo "    [dry-run] git tag -s $TAG -m \"sysforge $TAG\" && git tag -v $TAG"
    fi
fi

# ---------------------------------------------------------------------------
# Phase 2: pause for manual push
# ---------------------------------------------------------------------------

TAG_ON_REMOTE=0
if grep -q "refs/tags/$TAG$" < <(git ls-remote --tags origin "refs/tags/$TAG" 2>/dev/null); then
    TAG_ON_REMOTE=1
fi

if [[ "$TAG_ON_REMOTE" -eq 0 ]]; then
    echo
    echo "==> Phase 2: manual push required"
    if [[ "$DRY_RUN" -eq 1 ]]; then
        echo "    [dry-run] would prompt for: git push -u origin $RELEASE_BRANCH && git push origin $TAG"
    else
        echo "    Run in another shell:"
        echo
        echo "        git push -u origin $RELEASE_BRANCH && git push origin $TAG"
        echo
        read -r -p "    Press ENTER once pushed (or Ctrl-C to abort): " _
        # Verify (one retry).
        for _attempt in 1 2; do
            if grep -q "refs/tags/$TAG$" < <(git ls-remote --tags origin "refs/tags/$TAG" 2>/dev/null); then
                TAG_ON_REMOTE=1
                break
            fi
            sleep 2
        done
        if [[ "$TAG_ON_REMOTE" -eq 0 ]]; then
            echo "ERROR: $TAG not visible on origin." >&2
            echo "       Push it (git push -u origin $RELEASE_BRANCH && git push origin $TAG) and re-run this script." >&2
            exit 1
        fi
        echo "    $TAG visible on origin."
    fi
else
    echo
    echo "==> Phase 2: skipped — $TAG already on origin"
fi

# ---------------------------------------------------------------------------
# Phase 3: sha256, chroot, .SRCINFO
# ---------------------------------------------------------------------------

echo
echo "==> Phase 3: post-tag artifacts"

TARBALL_URL="https://github.com/KeithRaghubar/sysforge/archive/$TAG.tar.gz"
# Release artifacts (signed tarball, SHA256SUMS) are staged here and uploaded to
# the GitHub release in Phase 4. Kept until script exit so Phase 4 can read them.
RELEASE_STAGE="$(mktemp -d)"
trap 'rm -rf "$RELEASE_STAGE"' EXIT
ASSET_TARBALL="$RELEASE_STAGE/sysforge-$NEW.tar.gz"
ASSET_SIG="$ASSET_TARBALL.asc"
echo "    Fetching tarball + signing from $TARBALL_URL"

if [[ "$DRY_RUN" -eq 1 ]]; then
    SHA256="DRYRUN0000000000000000000000000000000000000000000000000000000000"
    echo "    [dry-run] would fetch tarball, sha256, and GPG-sign it"
    echo "    [dry-run] gpg --detach-sign --armor -o $ASSET_SIG <tarball>"
else
    # Download the exact bytes GitHub serves for this tag, then hash AND sign
    # that same file — the sha256 pins integrity, the detached .asc proves it
    # came from the maintainer key (verified downstream via PKGBUILD validpgpkeys).
    curl -fsSL "$TARBALL_URL" -o "$ASSET_TARBALL"
    SHA256=$(sha256sum "$ASSET_TARBALL" | awk '{print $1}')
    echo "    sha256: $SHA256"
    gpg --detach-sign --armor --yes -o "$ASSET_SIG" "$ASSET_TARBALL"
    gpg --verify "$ASSET_SIG" "$ASSET_TARBALL" >/dev/null 2>&1 \
        || { echo "ERROR: GPG signature of the release tarball failed to verify" >&2; exit 1; }
    # SHA256SUMS (+ its own detached signature) for non-makepkg consumers.
    ( cd "$RELEASE_STAGE" && sha256sum "sysforge-$NEW.tar.gz" > SHA256SUMS \
        && gpg --detach-sign --armor --yes -o SHA256SUMS.asc SHA256SUMS )
    echo "    signed: sysforge-$NEW.tar.gz.asc, SHA256SUMS.asc"
fi

if [[ "$DRY_RUN" -eq 0 ]]; then
    # Two-element sha256sums: the tarball hash, then SKIP for the detached
    # signature source (GPG-verified against validpgpkeys, not hashed).
    # Replace the whole array (it may span multiple lines from a prior release),
    # from the sha256sums= line through its closing paren.
    awk -v sha="$SHA256" '
        /^sha256sums=/ && !done {
            printf "sha256sums=(%c%s%c\n            %cSKIP%c)\n", 39, sha, 39, 39, 39
            done = 1
            if ($0 ~ /\)[[:space:]]*$/) next
            skipping = 1; next
        }
        skipping { if ($0 ~ /\)[[:space:]]*$/) skipping = 0; next }
        { print }
    ' PKGBUILD > PKGBUILD.sha256.tmp && mv PKGBUILD.sha256.tmp PKGBUILD
    echo "    PKGBUILD sha256sums updated (tarball + SKIP for .asc)"
else
    echo "    [dry-run] would update sha256sums in PKGBUILD (tarball hash + SKIP)"
fi

# GitHub release — created BEFORE chroot validation because the stable PKGBUILD's
# detached-signature source points at this release's download URL; makepkg (run by
# makechrootpkg below) must be able to fetch sysforge-$NEW.tar.gz.asc to verify it.
echo "    Publishing GitHub release $TAG with signed artifacts"
# GitHub caps a release body at 125000 characters. A longer notes file is
# published as its summary (everything above the first `## `) plus a link to
# the full file at the tag. Bytes >= characters, so measuring bytes is safe.
NOTES_FILE="docs/release-notes/$TAG.md"
NOTES_BODY="$RELEASE_STAGE/notes.md"
if [[ "$(wc -c < "$NOTES_FILE")" -le 125000 ]]; then
    cp "$NOTES_FILE" "$NOTES_BODY"
else
    {
        awk '/^## / { exit } { l[++n] = $0 }
             END { while (n > 0 && (l[n] ~ /^[[:space:]]*$/ || l[n] == "---")) n--
                   for (i = 1; i <= n; i++) print l[i] }' "$NOTES_FILE"
        echo
        echo "The full notes are too long for a GitHub release: [$NOTES_FILE](https://github.com/KeithRaghubar/sysforge/blob/$TAG/$NOTES_FILE)."
    } > "$NOTES_BODY"
    echo "    $NOTES_FILE exceeds GitHub's 125000-character limit: publishing its summary + a link"
fi
if [[ "$DRY_RUN" -eq 1 ]]; then
    echo "    [dry-run] gh release create $TAG --title \"sysforge $TAG\" \\"
    echo "    [dry-run]   --notes-file <release body> \\"
    echo "    [dry-run]   $ASSET_SIG SHA256SUMS SHA256SUMS.asc"
elif ! command -v gh >/dev/null 2>&1; then
    echo "ERROR: gh CLI not found — needed to publish the release + upload the signature." >&2
    echo "       Install: sudo pacman -S --needed github-cli && gh auth login" >&2
    exit 1
else
    if gh release view "$TAG" >/dev/null 2>&1; then
        # Idempotent resume: release already exists, just (re)upload the assets.
        echo "    release $TAG exists — uploading assets (--clobber)"
        gh release upload "$TAG" --clobber \
            "$ASSET_SIG" "$RELEASE_STAGE/SHA256SUMS" "$RELEASE_STAGE/SHA256SUMS.asc"
    else
        gh release create "$TAG" --title "sysforge $TAG" \
            --notes-file "$NOTES_BODY" \
            "$ASSET_SIG" "$RELEASE_STAGE/SHA256SUMS" "$RELEASE_STAGE/SHA256SUMS.asc"
    fi
    echo "    release published: $TARBALL_URL → asset sysforge-$NEW.tar.gz.asc"
fi

# Chroot validation
if [[ "$SKIP_CHROOT" -eq 0 ]]; then
    echo "    Validating PKGBUILDs in clean chroot ($CHROOT_ROOT)"
    chroot_build PKGBUILD     "PKGBUILD (stable)"
    chroot_build PKGBUILD-git "PKGBUILD-git (VCS)"
else
    echo "    [--skip-chroot or --dry-run] skipping clean-chroot validation"
fi

# .SRCINFO (stable)
echo "    Generating .SRCINFO"
if [[ "$DRY_RUN" -eq 0 ]]; then
    makepkg --printsrcinfo > .SRCINFO
else
    echo "    [dry-run] makepkg --printsrcinfo > .SRCINFO"
fi

# .SRCINFO-git via tmpdir
echo "    Generating .SRCINFO-git"
if [[ "$DRY_RUN" -eq 0 ]]; then
    # Clean up inline rather than via an EXIT trap — the RELEASE_STAGE trap set
    # in the sha256/sign step owns EXIT, and a second `trap ... EXIT` would clobber it.
    TMPDIR_GIT=$(mktemp -d)
    cp PKGBUILD-git "$TMPDIR_GIT/PKGBUILD"
    cp sysforge.install "$TMPDIR_GIT/"
    (cd "$TMPDIR_GIT" && makepkg --printsrcinfo > .SRCINFO)
    cp "$TMPDIR_GIT/.SRCINFO" .SRCINFO-git
    rm -rf "$TMPDIR_GIT"
else
    echo "    [dry-run] makepkg --printsrcinfo > .SRCINFO-git (via tmpdir)"
fi

# Second commit — only PKGBUILD has tracked changes (.SRCINFOs are gitignored).
if [[ "$DRY_RUN" -eq 0 ]]; then
    if ! git diff --quiet PKGBUILD; then
        git add PKGBUILD
        git commit -m "release: $TAG sha256"
        echo "    committed: release: $TAG sha256"
    else
        echo "    PKGBUILD unchanged — nothing to commit"
    fi
else
    echo "    [dry-run] git add PKGBUILD"
    echo "    [dry-run] git commit -m \"release: $TAG sha256\""
fi

# ---------------------------------------------------------------------------
# Phase 4: final instructions
# ---------------------------------------------------------------------------

cat <<EOF

==> Phase 4: done. The signed GitHub release $TAG is already published
    (tag, commits, and release tarball are GPG-signed).

    Manual steps remain (docs/RELEASE-CHECKLIST.md "Stage 7"):

    make release-pr      # push $RELEASE_BRANCH (it carries the sha256 commit), open the PR
    make release-merge   # once gates is green: MERGE COMMIT, never squash
                         # (the signed tagged commit must stay in main's history)
    make release-aur     # from main: both AUR repos at $NEW
EOF

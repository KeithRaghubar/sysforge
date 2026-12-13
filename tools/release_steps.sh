#!/usr/bin/env bash
# tools/release_steps.sh: one subcommand per code block of docs/RELEASE-CHECKLIST.md
# (4.0.1-DEV1), each behind a `make release-<step>` target.
#
# A block pasted line by line can break mid-line and half-run: the 4.0.1
# sysforge-git push cloned into /tmp/aur-sysforge- and every later line then
# failed against a directory that did not exist. Each step here runs as a unit
# and stops at its first failure. Blocks that already are one target (e2e,
# test-live, release-<bump>, release-resume) have no step of their own.
#
# Usage: bash tools/release_steps.sh <step> [KEYID]
#   hygiene           Stage 1: clean tree, then the bump the notes require
#   regen             Stage 2: regenerate DESIGN.md and the roadmap table; fail if either moved
#   static            Stage 3: ci-local, coverage-ratchet, audit (each reported)
#   coverage-restamp  Stage 3: re-stamp the coverage floor with the current suite size
#   container         Stage 4a: build the package, then both container smokes
#   vm-stable         Stage 4b: boot, vm-test, stop; boot, vm-e2e, stop
#   vm-git            Stage 4b: boot, both flavors, the stable -> git swap, stop
#   pr                Stage 7: push release/vX.Y.Z and open the release PR
#   merge             Stage 7: merge it with a merge commit, update main, check the tag is on it
#   aur-stable        Stage 7: publish PKGBUILD + .SRCINFO to the sysforge AUR repo
#   aur-git           Stage 7: publish PKGBUILD-git + .SRCINFO-git to sysforge-git
#   setup KEYID       Prerequisites: dev deps, release chroot, signing config
#
# Env: MAKE (default make), AUR_BASE (default ssh://aur@aur.archlinux.org),
#      SYSFORGE_CHROOT (default /var/lib/archbuild/extra-x86_64, as tools/release.sh).

set -euo pipefail

cd "$(dirname "$0")/.."

MAKE="${MAKE:-make}"
AUR_BASE="${AUR_BASE:-ssh://aur@aur.archlinux.org}"
CHROOT_ROOT="${SYSFORGE_CHROOT:-/var/lib/archbuild/extra-x86_64}"

die() { echo "ERROR: $*" >&2; exit 1; }

version() {
    sed -n 's/^version = "\(.*\)"$/\1/p' pyproject.toml | head -n1
}

require_clean() {
    local dirty line
    dirty="$(git status --short)"
    if [[ -n "$dirty" ]]; then
        echo "ERROR: $1" >&2
        while IFS= read -r line; do echo "         $line"; done <<<"$dirty" >&2
        exit 1
    fi
}

# Run each make target, report every result, and exit with the worst: 1 (a real
# break) beats 3 (harness unavailable, the container smokes' code) beats 0.
# make itself only ever exits 2, so the summary is where the distinction shows.
run_all() {
    local target rc worst=0 summary=()
    for target in "$@"; do
        rc=0
        "$MAKE" "$target" || rc=$?
        case "$rc" in
            0) summary+=("ok    $target") ;;
            3) summary+=("SKIP  $target (exit 3: harness unavailable, not a pass)")
               [[ "$worst" -eq 0 ]] && worst=3 ;;
            *) summary+=("FAIL  $target (exit $rc)"); worst=1 ;;
        esac
    done
    echo
    printf '%s\n' "${summary[@]}"
    return "$worst"
}

# Boot the VM, run the given targets in order, and stop the VM whatever happens,
# so a failed run does not leave qemu holding the snapshot.
with_vm() {
    local rc=0 target
    "$MAKE" vm-snapshot
    for target in "$@"; do
        "$MAKE" "$target" || { rc=$?; break; }
    done
    "$MAKE" vm-stop || true
    return "$rc"
}

srcinfo_pkgver() {
    sed -n 's/^[[:space:]]*pkgver = //p' "$1" | head -n1
}

# Clone an AUR repo into a fresh temp dir, copy the files in (src:dest pairs),
# and commit + push "Update to X.Y.Z". A second run finds nothing to commit.
aur_push() {
    local name="$1" pkgbuild="$2" srcinfo="$3" want="$4" ver dir pair
    ver="$(version)"
    [[ -f "$srcinfo" ]] || die "$srcinfo is missing; tools/release.sh Phase 3 generates it (make release-resume)"
    grep -qx "pkgver=$want\( .*\)\?" "$pkgbuild" \
        || die "$pkgbuild pkgver is not $want (pyproject.toml is $ver); push from main after the release PR merged"
    [[ "$(srcinfo_pkgver "$srcinfo")" == "$want" ]] \
        || die "$srcinfo pkgver is '$(srcinfo_pkgver "$srcinfo")', not $want: stale from an earlier release; make release-resume regenerates it"

    dir="$(mktemp -d)"
    # shellcheck disable=SC2064  # expand $dir now: it is local to this function
    trap "rm -rf '$dir'" EXIT
    git clone -q "$AUR_BASE/$name.git" "$dir/$name"
    shift 4
    for pair in "$@"; do
        cp "${pair%%:*}" "$dir/$name/${pair#*:}"
    done
    git -C "$dir/$name" add -A
    if git -C "$dir/$name" diff --cached --quiet; then
        echo "$name: already at $ver, nothing to push"
        return 0
    fi
    git -C "$dir/$name" commit -q -m "Update to $ver"
    git -C "$dir/$name" push -q origin HEAD
    echo "$name: pushed Update to $ver"
}

step="${1:-}"
case "$step" in
    hygiene)
        require_clean "working tree not clean; commit or stash first:"
        echo "on $(git rev-parse --abbrev-ref HEAD), clean"
        "$MAKE" -s next-bump
        ;;
    regen)
        "$MAKE" design roadmap-table
        require_clean "regeneration changed files; review and commit them before releasing:"
        echo "generated files up to date"
        ;;
    static)
        run_all ci-local coverage-ratchet audit
        ;;
    coverage-restamp)
        out="$("$MAKE" test 2>/dev/null | tee /dev/stderr)" || die "the suite failed; fix it before re-stamping"
        tests="$(grep -oE '[0-9]+ passed' <<<"$out" | tail -n1 | grep -oE '[0-9]+')" \
            || die "could not find the passed count in the test output"
        "$MAKE" coverage-ratchet-update "TESTS=$tests"
        echo "coverage floor re-stamped for $tests tests; commit tests/COVERAGE_BASELINE.md"
        ;;
    container)
        "$MAKE" vm-pkg-stable
        run_all container-smoke container-smoke-cachyos
        ;;
    vm-stable)
        with_vm vm-test
        # A boot of its own: it starts from a system with no sysforge on it.
        with_vm vm-e2e
        ;;
    vm-git)
        with_vm vm-pkg-all vm-install-stable vm-smoke vm-install-git vm-smoke
        ;;
    pr)
        ver="$(version)"
        [[ "$(git rev-parse --abbrev-ref HEAD)" == "release/v$ver" ]] || die "not on release/v$ver"
        require_clean "working tree not clean:"
        git push -u origin "release/v$ver"
        gh pr create --base main --head "release/v$ver" --title "release: v$ver" \
            --body "Release v$ver. Notes: docs/release-notes/v$ver.md"
        ;;
    merge)
        ver="$(version)"
        # Never squash or rebase: either rewrites the signed release commit and
        # leaves the v$ver tag outside main's history.
        gh pr merge "release/v$ver" --merge --delete-branch
        git switch main
        git pull --ff-only
        git merge-base --is-ancestor "v$ver" main || die "v$ver is not an ancestor of main"
        echo "v$ver is on main"
        ;;
    aur-stable)
        ver="$(version)"
        aur_push sysforge PKGBUILD .SRCINFO "$ver" \
            PKGBUILD:PKGBUILD .SRCINFO:.SRCINFO sysforge.install:sysforge.install
        ;;
    aur-git)
        ver="$(version)"
        # The -git suffixed sources land under the plain names the AUR expects.
        aur_push sysforge-git PKGBUILD-git .SRCINFO-git "$ver.r0.g0000000" \
            PKGBUILD-git:PKGBUILD .SRCINFO-git:.SRCINFO sysforge.install:sysforge.install
        ;;
    setup)
        keyid="${2:-$(git config --global user.signingkey || true)}"
        [[ -n "$keyid" ]] || die "no signing key: make release-setup KEYID=<gpg key id>"
        "$MAKE" dev-deps
        "$MAKE" dev-deps-list
        if [[ ! -d "$CHROOT_ROOT/root" ]]; then
            sudo mkdir -p "$CHROOT_ROOT"
            sudo mkarchroot "$CHROOT_ROOT/root" base-devel
        else
            echo "release chroot present: $CHROOT_ROOT/root"
        fi
        git config --global user.signingkey "$keyid"
        git config --global commit.gpgsign true
        echo "signing with $keyid"
        ;;
    *)
        echo "ERROR: unknown step '${step}'. Steps: hygiene regen static coverage-restamp" \
             "container vm-stable vm-git pr merge aur-stable aur-git setup" >&2
        exit 2
        ;;
esac

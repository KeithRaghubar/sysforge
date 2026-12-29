#!/usr/bin/env bash
# Release-time check (3.5.0-DEV26): build the real toolchain, then the real
# kernel with it, on this machine, and check provenance, never speed:
#
#   1. the kernel's compiled code (`.comment` of vmlinux or a module) names the
#      clang version build_state.toml recorded for the toolchain (the
#      toolchain stage's clang record; else the kernel record's fingerprint);
#   2. that record carries the toolchain variant the stage left in
#      pipeline_state.toml (or EXPECT_VARIANT);
#   3. `update --dry-run --json` reports no toolchain drift for the kernel;
#   4. the drift leg: with the stock LLVM suite put in place of the sysforge
#      one, `update --dry-run --json` reports the kernel as drifted; the
#      sysforge suite is then reinstalled from its archives in PKGDEST, on
#      success or failure; without all of them the leg refuses before it swaps
#      anything. Skipped when the stage installed the repos' LLVM: there is no
#      sysforge suite to swap.
#
# LLVM toolchains only. Up to hours long when LLVM is built from source, so it is a step in docs/RELEASE-CHECKLIST.md for minor and major
# releases, not CI or the VM tier. Run it as your own user from a shell that
# can sudo.
#
# Usage: tools/toolchain-kernel-provenance.sh [--skip-build] [--no-drift-leg]
#   --skip-build    check what the last `run toolchain` + `run kernel` left
#                   (for re-running the assertions without the hours of builds)
#   --no-drift-leg  stop before step 4: changes nothing on the system
# Env: SYSFORGE (default: sysforge), EXPECT_VARIANT (default: what the stage left),
#      SYSFORGE_STATE_DIR (default: /var/lib/sysforge)
set -euo pipefail

SYSFORGE=${SYSFORGE:-sysforge}
EXPECT_VARIANT=${EXPECT_VARIANT:-}
STATE_DIR=${SYSFORGE_STATE_DIR:-/var/lib/sysforge}
BUILD=1
DRIFT_LEG=1
for a in "$@"; do
    case $a in
        --skip-build) BUILD=0 ;;
        --no-drift-leg) DRIFT_LEG=0 ;;
        -h|--help) sed -n '2,/^set -/p' "$0" | sed '$d; s/^# \{0,1\}//'; exit 0 ;;
        *) echo "unknown argument: $a" >&2; exit 2 ;;
    esac
done

failures=0
step() { printf '\n==> %s\n' "$*"; }
ok()   { printf '  ok    %s\n' "$*"; }
bad()  { printf '  FAIL  %s\n' "$*"; failures=$((failures + 1)); }
die()  { printf 'error: %s\n' "$*" >&2; exit 1; }

for tool in python3 readelf pacman sudo; do
    command -v "$tool" >/dev/null || die "$tool is not installed"
done

# records STAGE: "pkgname<TAB>pkgbase<TAB>toolchain_variant<TAB>fingerprint<TAB>pkgver"
# for every build_state.toml record the stage owns.
records() {
    python3 - "$STATE_DIR/build_state.toml" "$1" <<'PY'
import sys, tomllib
with open(sys.argv[1], "rb") as f:
    state = tomllib.load(f)
for name, e in sorted(state.items()):
    if isinstance(e, dict) and e.get("owner_stage") == sys.argv[2]:
        print("\t".join([name, e.get("pkgbase", ""), e.get("toolchain_variant", ""),
                         e.get("toolchain_fingerprint", ""), e.get("pkgver", "")]))
PY
}

# drifted PKGBASE...: the pkgbases among the arguments that
# `update --dry-run --json` lists under toolchain drift. The kernel belongs to
# its stage, so update looks at it only with --include-stage-owned.
drifted() {
    "$SYSFORGE" update --dry-run --offline --include-stage-owned --json </dev/null | python3 -c '
import json, sys
want = set(sys.argv[1:])
body = json.load(sys.stdin)
for p in body["drift"]["toolchain"]["packages"]:
    if p["pkgbase"] in want:
        print(p["pkgbase"])
' "$@"
}

if (( BUILD )); then
    step "run toolchain (hours)"
    "$SYSFORGE" run toolchain
    step "run kernel"
    "$SYSFORGE" run kernel
fi

[[ -f $STATE_DIR/build_state.toml ]] || die "no $STATE_DIR/build_state.toml"
mapfile -t kernel_rows < <(records kernel)
mapfile -t toolchain_rows < <(records toolchain)
(( ${#kernel_rows[@]} )) || die "build_state.toml has no kernel-stage record; run \`run kernel\` first"

if [[ -z $EXPECT_VARIANT ]]; then
    EXPECT_VARIANT=$(python3 - "$STATE_DIR/pipeline_state.toml" <<'PY'
import sys, tomllib
with open(sys.argv[1], "rb") as f:
    print(tomllib.load(f).get("stages", {}).get("toolchain", {}).get("result", {}).get("variant", ""))
PY
    )
fi
case $EXPECT_VARIANT in
    pgo_llvm|stock_llvm) ;;
    *) die "the toolchain stage left variant '${EXPECT_VARIANT:-none}'; this check covers the LLVM toolchain only" ;;
esac

IFS=$'\t' read -r kname kbase kvariant kfp _ <<<"${kernel_rows[0]}"
kernel_names=()
for row in "${kernel_rows[@]}"; do kernel_names+=("${row%%$'\t'*}"); done

step "the kernel record carries the toolchain variant"
if [[ $kvariant == "$EXPECT_VARIANT" ]]; then
    ok "$kname: toolchain_variant = $kvariant"
else
    bad "$kname: toolchain_variant = ${kvariant:-<none>}, expected $EXPECT_VARIANT"
fi

step "the kernel's code was compiled by the recorded clang"
recorded=""
for row in "${toolchain_rows[@]}"; do
    IFS=$'\t' read -r name _ _ _ ver <<<"$row"
    if [[ $name == clang || $name == clang-sysforge ]]; then
        recorded="clang version $ver"
        ok "the toolchain stage recorded $name $ver"
    fi
done
if [[ -z $recorded ]]; then
    recorded=$(grep -oE 'clang version [0-9][0-9.]*' <<<"$kfp" || true)
    recorded=${recorded%%$'\n'*}
    [[ -n $recorded ]] && ok "no toolchain-stage clang record; $kname's fingerprint names $recorded"
fi
[[ -n $recorded ]] || bad "no clang version recorded: no toolchain-stage clang record, and $kname's fingerprint names none"
# vmlinux ships with the headers package; without it, read one module.
files=$(pacman -Qlq "${kernel_names[@]}" 2>/dev/null || true)
obj=$(grep -m1 '/vmlinux$' <<<"$files" || true)
shown=$obj
if [[ -z $obj ]]; then
    mod=$(grep -m1 -E '\.ko(\.zst|\.xz|\.gz)?$' <<<"$files" || true)
    [[ -n $mod ]] || die "no vmlinux or module in ${kernel_names[*]}"
    tmp=$(mktemp)
    trap 'rm -f "$tmp"' EXIT
    case $mod in
        *.zst) zstd -dqc "$mod" >"$tmp" ;;
        *.xz)  xz -dc "$mod" >"$tmp" ;;
        *.gz)  gzip -dc "$mod" >"$tmp" ;;
        *)     cp "$mod" "$tmp" ;;
    esac
    obj=$tmp
    shown="a module"
fi
comment=$(readelf -p .comment "$obj" 2>/dev/null || true)
if [[ -n $recorded ]] && grep -qF "$recorded" <<<"$comment"; then
    ok "$shown names \"$recorded\""
elif [[ -n $recorded ]]; then
    bad "the kernel's .comment does not name \"$recorded\":"
    printf '%s\n' "$comment" | sed 's/^/        /'
fi

step "update --dry-run reports no toolchain drift for the kernel"
hit=$(drifted "$kbase")
if [[ -z $hit ]]; then ok "$kbase is not drifted"; else bad "$kbase reported drifted"; fi

finish() {
    printf '\n'
    if (( failures )); then
        echo "provenance: $failures check(s) failed"
        exit 1
    fi
    echo "provenance: all checks passed"
    exit 0
}
(( DRIFT_LEG )) || finish

if [[ $EXPECT_VARIANT == stock_llvm ]] && (( ! ${#toolchain_rows[@]} )); then
    step "drift leg: skipped, the toolchain is the repos' LLVM (no sysforge suite to swap out)"
    finish
fi

step "drift leg: the stock LLVM suite in place of the sysforge one"
(( ${#toolchain_rows[@]} )) || die "build_state.toml has no toolchain-stage record to swap out"
# The stock name of each sysforge toolchain package (a -sysforge rename
# replaces its stock name).
stock=()
archives=()
# shellcheck disable=SC1090,SC1091,SC2153  # the host's makepkg configuration
pkgdest=${PKGDEST:-$(set +eu; . /etc/makepkg.conf; [[ -r ~/.makepkg.conf ]] && . ~/.makepkg.conf; echo "$PKGDEST")}
for row in "${toolchain_rows[@]}"; do
    name=${row%%$'\t'*}
    pacman -Qq "$name" >/dev/null 2>&1 || continue
    s=${name%-sysforge}
    pacman -Si "$s" >/dev/null 2>&1 || continue
    stock+=("$s")
    # What puts it back. PKGDEST only: pacman's own cache can hold the repos'
    # build under the same file name.
    file=$(find "${pkgdest:-/nonexistent}" -maxdepth 1 -name "$(pacman -Q "$name" | tr ' ' '-')-*.pkg.tar*" \
        ! -name '*.sig' 2>/dev/null | head -n1)
    [[ -n $file ]] || die "no archive of the installed $name in PKGDEST (${pkgdest:-unset}) to put it back from; use --no-drift-leg"
    archives+=("$file")
done
(( ${#stock[@]} )) || die "no repo carries any of the installed toolchain packages"

# shellcheck disable=SC2329  # invoked by the EXIT trap
restore() {
    step "restore: the sysforge toolchain from its archives"
    sudo pacman -U --noconfirm --ask=4 "${archives[@]}" \
        || echo "error: restoring failed; run by hand: sudo pacman -U ${archives[*]}" >&2
}
trap 'rm -f "${tmp:-}"; restore' EXIT

# --ask=4 answers the conflict question yes (a -sysforge build conflicts with
# its stock name); no -y, so pacman takes what the cache already holds.
sudo pacman -S --noconfirm --ask=4 "${stock[@]}"
hit=$(drifted "$kbase")
if [[ $hit == "$kbase" ]]; then
    ok "$kbase reported drifted against the stock toolchain"
else
    bad "$kbase not reported drifted with the stock toolchain installed"
fi
finish

#!/bin/sh
# pacman-hook-helper.sh — drop a sentinel for sysforge update reminders.
#
# Invoked by /usr/share/libalpm/hooks/sysforge-*.hook with one of:
#   kernel       — kernel package changed
#   toolchain    — toolchain package changed
#   buildstate   — any package changed (build-state refresh nudge)
#   artifacts    — any package changed (artifact-drift recheck nudge)
#   linkage      — any package changed: run the linkage scan (4.1.0-F6)
#
# Hooks run as root mid-pacman-transaction. Three correctness rules:
#   (1) never fail — exit 0 even on permission/IO errors so we cannot
#       break a pacman transaction;
#   (2) be fast — total work is one mkdir + one append (and, rarely, a
#       rewrite of a file past 64 KiB). `linkage` is the one
#       kind that does real work first: it runs sysforge's scan of the
#       packages it can rebuild (sysforge/primitives/linkage.py), whose report
#       goes to stderr for pacman to show and whose broken package names, on
#       stdout, become the sentinel's payload. No names, no sentinel;
#   (3) never follow a link (B37) — /var/lib/sysforge is root:sysforge 2775
#       with no sticky bit, so any group member can rename `sentinels` and
#       plant a symlink (or a symlinked/FIFO `sentinels/<kind>`) in its place.
#       We cd into the dir and verify the physical path and owner, so a later
#       swap cannot redirect us, then append with O_NOFOLLOW|O_NONBLOCK.
#
# Sentinel layout: /var/lib/sysforge/sentinels/<kind> contains the timestamp
# and (for hooks marked NeedsTargets) the target package list piped on stdin.
# SYSFORGE_SENTINEL_DIR overrides the directory for the test suite only.

set -u

kind="${1:-buildstate}"
dir="${SYSFORGE_SENTINEL_DIR:-/var/lib/sysforge/sentinels}"

case "$kind" in
    ''|*/*|.|..) exit 0 ;;
esac

payload=""
if [ "$kind" = linkage ]; then
    # Find the sysforge package: the system's (a packaged install), or, when
    # this script is a dev install's symlink into a checkout, that checkout.
    # python -I keeps root from importing anything from the cwd, PYTHONPATH or
    # a user site dir.
    self=$(readlink -f "$0" 2>/dev/null) || self="$0"
    tree=${self%/tools/pacman-hook-helper.sh}
    [ "$tree" != "$self" ] && [ -f "$tree/sysforge/primitives/linkage.py" ] || tree=""
    # Its stdout is the payload; its stderr, the report, reaches pacman as is.
    payload=$(/usr/bin/python3 -I -c '
import sys
if sys.argv[1]:
    sys.path.insert(0, sys.argv[1])
try:
    from sysforge.primitives.linkage import hook_main
except Exception:
    sys.exit(0)
sys.exit(hook_main())
' "$tree" </dev/null) || payload=""
    [ -n "$payload" ] || exit 0
fi

mkdir -p "$dir" 2>/dev/null || exit 0
cd "$dir" 2>/dev/null || exit 0

# A symlinked `sentinels` resolves elsewhere; a dir a group member created
# in a race is not ours. Either way, touch nothing.
[ "$(pwd -P)" = "$dir" ] || exit 0
[ "$(stat -c %u . 2>/dev/null)" = "$(id -u)" ] || exit 0

# Heal the dir to root:sysforge 2775 (B1). The shipped tmpfiles.d entry sets
# this, but this hook — running as root mid-transaction — can win the ordering
# race and create the dir root:root 0755, which then blocks the unprivileged
# `sysforge update` process (build user, in the sysforge group) from writing the
# self-install sentinel. Without that sentinel the external-install reconcile
# treats sysforge's own `pacman -U` builds as external and mass-demotes them.
# Acts on `.`, the verified inode we hold, never on a path a member can swap.
# Best-effort — never fail the transaction (the group may not exist yet).
chgrp sysforge . 2>/dev/null || true
chmod 2775 . 2>/dev/null || true

# Only append to a regular file (or create one). A symlink is refused here and
# again by O_NOFOLLOW at open; nonblock makes a planted FIFO fail rather than
# hang the transaction.
if [ -e "$kind" ] || [ -L "$kind" ]; then
    [ -f "$kind" ] && [ ! -L "$kind" ] || exit 0
fi

# Append rather than overwrite so the consumer can see all events between
# two `sysforge update` runs. The consumer unlinks after reading; compact()
# below bounds the file on a system where `update` never runs.
{
    printf '%s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)"
    if [ -n "$payload" ]; then
        printf '%s\n' "$payload"
    elif [ ! -t 0 ]; then
        cat 2>/dev/null || true
    fi
    printf '\n'
} | dd of="./$kind" oflag=append,nofollow,nonblock conv=notrunc status=none \
    2>/dev/null || exit 0

# Past 64 KiB, rewrite the file with each package name once, under its latest
# timestamp: that is all install_reconcile reads from it (4.2.0-B8), so the
# size is bounded by the number of package names, not of transactions. The
# directory is group-writable, so no file in it is ever reopened by name: the
# new text is held in memory, the old file is unlinked, and conv=excl (O_EXCL)
# refuses to open anything planted in its place, a link included.
compact() {
    text=$(dd if="./$kind" iflag=nofollow,nonblock status=none 2>/dev/null | awk '
        /^[0-9-]+T[0-9:]+Z$/ { stamp = $0; next }
        NF && (stamp "") >= (seen[$0] "") { seen[$0] = stamp }
        END {
            block[stamp] = ""
            for (name in seen) block[seen[name]] = block[seen[name]] name "\n"
            for (s in block) printf "%s\n%s\n", s, block[s]
        }' 2>/dev/null)
    [ -n "$text" ] || return 0
    umask 022
    rm -f "./$kind" 2>/dev/null || return 0
    printf '%s\n\n' "$text" \
        | dd of="./$kind" conv=excl oflag=nofollow status=none 2>/dev/null
}
size=$(stat -c %s "./$kind" 2>/dev/null) || size=0
[ "$size" -gt 65536 ] && compact

exit 0

#!/bin/sh
# notify-helper.sh — what the sysforge-notify and sysforge-prepare user units run.
#
#   notify-helper.sh notify [--login|--prepared]   the desktop notification
#   notify-helper.sh prepare                       build the repair, install nothing
#
# It finds the sysforge package as pacman-hook-helper.sh does: the system's (a
# packaged install) or, when this script is a dev install's symlink into a
# checkout, that checkout. Runs as the logged-in user.
set -u

self=$(readlink -f "$0") || self="$0"
tree=${self%/tools/notify-helper.sh}
[ "$tree" != "$self" ] && [ -f "$tree/sysforge/notify.py" ] || tree=""

case "${1:-}" in
    notify)
        shift
        module=sysforge.notify ;;
    prepare)
        set -- repair --prepare --unattended
        module=sysforge.cli ;;
    *)
        echo "usage: $0 {notify [--login|--prepared]|prepare}" >&2
        exit 2 ;;
esac

exec /usr/bin/python3 -I -c '
import importlib, sys
tree, module = sys.argv[1:3]
sys.argv[:3] = ["sysforge"]
if tree:
    sys.path.insert(0, tree)
sys.exit(importlib.import_module(module).main())
' "$tree" "$module" "$@"

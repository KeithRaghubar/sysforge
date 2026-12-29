#!/usr/bin/env bash
# record-demo.sh -- re-record the terminal recordings under docs/assets/.
#
# Usage: record-demo.sh [TAPE...]   (default: every docs/assets/*.tape)
#
# Each tape runs real commands in a fresh Arch container (tools/demo/), set up
# to the end of the Quick start's step 3: sysforge built from this branch's
# committed HEAD and the one-time setup done. That setup runs once and is saved
# as an image; every tape then gets its own container from it, so no recording
# depends on another or on this machine's packages, config or paths, and up to
# three are recorded at once.
#
# A chart in docs/assets/diagrams.toml with a `strip` has its steps drawn above
# the recording, the running one highlighted (tools/demo/add_steps.py).
set -euo pipefail

repo=$(cd "$(dirname "$0")/.." && pwd)
base=sysforge-demo:base
ready=sysforge-demo:ready

for tool in vhs podman ffmpeg rsvg-convert; do
    if ! command -v "$tool" >/dev/null; then
        echo "record-demo: $tool is not installed (sudo pacman -S $tool)" >&2
        exit 1
    fi
done

cd "$repo"
if [[ $# -gt 0 ]]; then
    tapes=("$@")
else
    tapes=(docs/assets/*.tape)
fi
for tape in "${tapes[@]}"; do
    vhs validate "$tape" >/dev/null || { vhs validate "$tape"; exit 1; }
done
branch=$(git branch --show-current)
commit=$(git rev-parse HEAD)
if [[ -n $(git status --porcelain) ]]; then
    echo "record-demo: note: uncommitted changes are not in the recording (it builds $branch's HEAD)" >&2
fi

echo "==> Building $base"
podman build -q --pull=newer --build-arg SYNC_STAMP="$(date -u +%F)" -t "$base" -f tools/demo/Containerfile tools/demo >/dev/null

echo "==> Installing sysforge ($branch) and running the one-time setup"
podman rm -f -t 0 sysforge-demo-prep >/dev/null 2>&1 || true
podman run -d --name sysforge-demo-prep -v "$repo:/src/sysforge:ro" "$base" >/dev/null
trap 'podman rm -f -t 0 sysforge-demo-prep >/dev/null 2>&1 || true' EXIT
podman exec -u demo -w /home/demo sysforge-demo-prep /src/sysforge/tools/demo/prepare.sh "$commit" \
    >/dev/null
podman commit -q sysforge-demo-prep "$ready" >/dev/null
podman rm -f -t 0 sysforge-demo-prep >/dev/null

work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT

record() {
    local tape=$1 scenario name dir
    scenario=$(basename "$tape" .tape)
    name=sysforge-demo-$scenario
    dir=$work/$scenario
    mkdir "$dir"
    # vhs also saves each frame, which is where add_steps.py finds the steps.
    # Its tapes take relative output paths only.
    sed 's|^Output .*|Output raw.gif\nOutput frames/|' "$tape" > "$dir/run.tape"
    podman rm -f -t 0 "$name" >/dev/null 2>&1 || true
    podman run -d --name "$name" "$ready" >/dev/null
    (cd "$dir" && DEMO_CONTAINER=$name vhs run.tape >vhs.log 2>&1) || { cat "$dir/vhs.log" >&2; return 1; }
    podman rm -f -t 0 "$name" >/dev/null
    tools/demo/add_steps.py "$scenario" "$dir/frames" "$dir/raw.gif" "docs/assets/$scenario.gif"
    rm -rf "$dir"
    echo "==> Recorded docs/assets/$scenario.gif"
}

failed=0
for tape in "${tapes[@]}"; do
    while (($(jobs -rp | wc -l) >= 3)); do wait -n || failed=1; done
    record "$tape" &
done
while (($(jobs -p | wc -l))); do wait -n || failed=1; jobs >/dev/null; done
exit $failed

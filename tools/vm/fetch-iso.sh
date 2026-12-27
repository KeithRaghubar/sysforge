#!/usr/bin/env bash
# fetch-iso.sh — download the current Arch installer ISO into the VM directory
# (`make vm-fetch-iso`), for `make vm-iso` to boot.
#
# The ISO is kept only when it matches the mirror's sha256sums.txt and its
# signature is from a key pacman trusts (`pacman-key --verify`: the
# archlinux-keyring already on this machine, so no key is looked up online).
#
# vm-iso boots the single *.iso in the directory, so ISOs fetched earlier are
# removed once the new one verifies. They are listed in .fetched-isos; an ISO
# that isn't listed was put there by hand, and then this stops before
# downloading anything rather than delete it or leave two.
#
# Env: SYSFORGE_VM_DIR  the VM directory (default ~/.local/share/sysforge-vm)
#      VM_ISO_MIRROR    where to download from
#                       (default https://geo.mirror.pkgbuild.com/iso/latest/)
set -euo pipefail

VM_DIR="${SYSFORGE_VM_DIR:-$HOME/.local/share/sysforge-vm}"
MIRROR="${VM_ISO_MIRROR:-https://geo.mirror.pkgbuild.com/iso/latest/}"
MIRROR="${MIRROR%/}"
FETCHED="$VM_DIR/.fetched-isos"

die() { printf 'error: %s\n' "$*" >&2; exit 1; }

for tool in curl sha256sum pacman-key; do
    command -v "$tool" >/dev/null || die "$tool is not installed"
done
mkdir -p "$VM_DIR"

fetched=()
[[ -f $FETCHED ]] && mapfile -t fetched <"$FETCHED"
was_fetched() {
    local f
    for f in "${fetched[@]}"; do [[ $f == "$1" ]] && return 0; done
    return 1
}

shopt -s nullglob
present=("$VM_DIR"/*.iso)
shopt -u nullglob
by_hand=()
for iso in "${present[@]}"; do
    was_fetched "${iso##*/}" || by_hand+=("$iso")
done
if (( ${#by_hand[@]} )); then
    echo "These ISOs were put in the VM directory by hand:" >&2
    printf '  %s\n' "${by_hand[@]}" >&2
    die "move or delete them first, or keep using them: make vm-iso boots the single ISO there"
fi

work=$(mktemp -d "$VM_DIR/.fetch-iso.XXXXXX")
trap 'rm -rf "$work"' EXIT

curl -fsSL "$MIRROR/sha256sums.txt" -o "$work/sha256sums.txt" \
    || die "could not read $MIRROR/sha256sums.txt"
# The dated name, not the archlinux-x86_64.iso alias: it says which release this is.
line=$(grep -m1 -E '^[0-9a-f]{64}  archlinux-[0-9.]+-x86_64\.iso$' "$work/sha256sums.txt") \
    || die "$MIRROR/sha256sums.txt names no Arch installer ISO"
name=${line##* }

if [[ -f $VM_DIR/$name ]]; then
    echo "$VM_DIR/$name is the current release; nothing to download."
    exit 0
fi

echo "Downloading $name from $MIRROR"
curl -fsSL "$MIRROR/$name.sig" -o "$work/$name.sig" || die "could not download $name.sig"
curl -fL --progress-bar "$MIRROR/$name" -o "$work/$name" || die "could not download $name"

(cd "$work" && sha256sum --quiet --check - <<<"$line") \
    || die "$name does not match the mirror's checksum; not kept"
pacman-key --verify "$work/$name.sig" "$work/$name" \
    || die "$name has no valid signature from a key pacman trusts; not kept (is archlinux-keyring up to date?)"

# Listed before the move: an interruption between the two must not leave a
# fetched ISO that looks hand-placed.
printf '%s\n' "$name" >>"$FETCHED"
mv "$work/$name" "$VM_DIR/$name"
for old in "${fetched[@]}"; do
    if [[ -n $old && $old != */* && $old != "$name" && -f $VM_DIR/$old ]]; then
        rm -f "${VM_DIR:?}/$old"
        echo "Removed the older $old"
    fi
done
printf '%s\n' "$name" >"$FETCHED"
echo "Ready: $VM_DIR/$name (boot it with make vm-iso)"

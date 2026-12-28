# shellcheck shell=bash
# Beside another AUR helper (4.2.0-DOC3): a package installed the way any helper
# does it, with makepkg and pacman, is found by `update`, becomes a sysforge
# build once rebuilt, and carries the group that keeps other tools off it.
# That the hook names a package whoever installed it is 15-no-setup's part.
# Networked: the package and its older release come from the AUR.
# start: ready

src=~/helper-cache/cbonsai
step "another tool installs the previous release"
git clone -q https://aur.archlinux.org/cbonsai.git "$src"
new=$(git -C "$src" show HEAD:.SRCINFO | sed -n 's/^\tpkgver = //p')
git -C "$src" reset -q --hard "$(git -C "$src" log -1 --format=%h --invert-grep --grep="$new" -- PKGBUILD)"
(cd "$src" && makepkg -si --noconfirm </dev/null)
old=$(pacman -Q cbonsai | cut -d' ' -f2)
[[ $old != "$new"-* ]] || fail "the older release has the newest version, $new"
if pacman -Qg sf-build 2>/dev/null | grep -q cbonsai; then fail "cbonsai is in sf-build before sysforge built it"; fi

# A --here run has already built the new release in 10-quickstart, and update
# would install that file instead of building (4.2.0-B15).
find ~ -name "cbonsai-*$new-*.pkg.tar*" -delete

step "update covers it without being told about it"
output_has "cbonsai: $old" sysforge update --dry-run --no-sysupgrade </dev/null \
    || fail "update --dry-run did not list cbonsai"
[[ $(pacman -Q cbonsai | cut -d' ' -f2) == "$old" ]] || fail "a dry run changed cbonsai"

step "the rebuild makes it a sysforge build"
sysforge update --yes --no-review --no-sysupgrade </dev/null
[[ $(pacman -Q cbonsai | cut -d' ' -f2) == "$new"-* ]] || fail "update did not install cbonsai $new"
[[ $(state_get cbonsai build_mode) == source_built ]] || fail "cbonsai's record is not source_built"

step "IgnoreGroup tells other tools to leave it alone"
# What a helper reads: pacman's configuration, and the package's group.
if [[ $(pacman-conf IgnoreGroup) != *sf-build* ]]; then
    sudo sed -i '/^\[options\]/a IgnoreGroup = sf-build' /etc/pacman.conf
fi
pacman-conf IgnoreGroup | grep -qx sf-build || fail "pacman does not read IgnoreGroup = sf-build"
pacman -Qg sf-build | grep -qx 'sf-build cbonsai' || fail "cbonsai is not in the sf-build group"
assert_no_sentinel

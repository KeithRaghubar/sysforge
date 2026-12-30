# shellcheck shell=bash
# Levels 1 and 2 with nothing set up (4.2.0-DEV2): `setup` and the `run` stages
# never ran, and the broken package came from plain makepkg and pacman. The
# hook names it, doctor finds it, the command both print repairs it, and it
# stays with the tool that installed it (4.2.0-F3).
# start: installed

# build_pkg NAME: build and install tools/e2e/pkgs/NAME without sysforge.
build_pkg() {
    (cd "$1" && makepkg -f --noconfirm </dev/null)
    sudo pacman -U --noconfirm "$1"/*-"$2"-1-*.pkg.tar.* 2>&1
}

lib=$(stage_pkg e2e-sflib)
app=$(stage_pkg e2e-sfapp)
build_pkg "$lib" 1.0 >/dev/null
build_pkg "$app" 1.0 >/dev/null
[[ $(e2e-sfapp) == 42 ]] || fail "e2e-sfapp does not run"

step "a check of a working system finds nothing to repair"
sysforge repair e2e-sfapp </dev/null
sysforge doctor pkg e2e-sfapp </dev/null
# glibc's memusagestat needs gd, which a fresh system lacks: information, not a
# warning (4.2.0-B14).
out=$(sysforge doctor pkg glibc --abi </dev/null 2>&1) || fail "doctor found glibc broken: $out"
grep "libgd.so.3" <<<"$out" | grep -q "INFO.*optional dependency.*gd" \
    || fail "doctor did not put libgd.so.3 down to the optional gd: $out"

step "a plugin for an optional library is no break, for repair and the hook too"
# The files database says that gd has the library (4.2.0-B16).
sudo pacman -Fy --noconfirm >/dev/null
opt=$(stage_pkg e2e-sfopt)
out=$(build_pkg "$opt" 1.0) || fail "installing e2e-sfopt failed: $out"
if grep "repair before you reboot\|e2e-sfopt:" <<<"$out"; then fail "the hook named e2e-sfopt"; fi
sysforge repair e2e-sfopt --dry-run </dev/null || fail "repair would rebuild e2e-sfopt"
out=$(sysforge doctor pkg e2e-sfopt --abi </dev/null 2>&1) || fail "doctor found e2e-sfopt broken: $out"
grep -q "libgd.so.3.*optional dependency gd" <<<"$out" || fail "doctor did not name gd: $out"

step "the hook names the package a library upgrade breaks"
sed -i "s/^_so=.*/_so=2/; s/^pkgver=.*/pkgver=2.0/" "$lib/PKGBUILD"
out=$(build_pkg "$lib" 2.0) || fail "the library upgrade failed: $out"
echo "$out"
grep -q 'e2e-sfapp: /usr/bin/e2e-sfapp needs libsfe2e.so.1' <<<"$out" || fail "the hook did not name e2e-sfapp"
cmd=$(sed -n 's/^.*repair before you reboot: //p' <<<"$out")

step "doctor finds it and names the same command"
out=$(sysforge doctor pkg e2e-sfapp </dev/null 2>&1) && fail "doctor passed a broken e2e-sfapp"
echo "$out"
grep -q "$cmd e2e-sfapp" <<<"$out" || fail "doctor did not print $cmd"

step "the command repairs it"
expect_exit 1 sysforge repair --dry-run </dev/null
expect_exit 2 sysforge repair </dev/null
# A local package: its PKGBUILD is found in the directory it was built from.
(cd ~/e2e && $cmd --yes </dev/null)
[[ $(e2e-sfapp) == 42 ]] || fail "$cmd did not repair e2e-sfapp"

step "and leaves it to the tool that installed it"
if pacman -Qi e2e-sfapp | grep -q sf-build; then fail "the repair put e2e-sfapp in sf-build"; fi
mode=""
[[ ! -e $STATE_DIR/build_state.toml ]] || mode=$(state_get e2e-sfapp build_mode)
[[ -z $mode || $mode == pacman ]] || fail "the repair recorded e2e-sfapp as a sysforge build"

step "the other level 2 commands run"
sysforge extras </dev/null
expect_exit_in "0 1" sysforge graphics check </dev/null
expect_exit_in "0 1 2" sysforge revert-to-stock e2e-sfapp --dry-run </dev/null
assert_no_sentinel

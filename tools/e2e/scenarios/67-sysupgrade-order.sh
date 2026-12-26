# shellcheck shell=bash
# `update --sysupgrade` runs `pacman -Syu` before it builds (4.1.0-F5). Run
# last, the upgrade replaced what the run's builds had just linked against.
# A local repo, listed ahead of the real ones, makes each bump deterministic.
# The real repos stay: without them every installed package looks foreign and
# `update` tries each in the AUR (minutes). Under `run.sh --here` (CI) every
# scenario shares this system, so pacman.conf and the packages are put back
# on exit.
# start: ready

repo=/tmp/e2e-repo
mkdir -p "$repo"
sudo cp /etc/pacman.conf /etc/pacman.conf.e2e-67
cleanup_67() {
    sysforge uninstall --yes e2e-sfuser e2e-sfapp e2e-sflib </dev/null >/dev/null 2>&1 || true
    sudo mv /etc/pacman.conf.e2e-67 /etc/pacman.conf
    sudo rm -f /var/lib/pacman/sync/e2e.db
}
trap cleanup_67 EXIT
# The line `sysforge setup` offers to add; the e2e image has not taken it.
grep -q '^IgnoreGroup *= *sf-build' /etc/pacman.conf \
    || sudo sed -i '0,/^\[options\]/s//[options]\nIgnoreGroup = sf-build/' /etc/pacman.conf
# Ahead of [core], so its packages win; SigLevel: they are unsigned.
sudo sed -i "0,/^\[core\]/s|^\[core\]|[e2e]\nSigLevel = Never\nServer = file://$repo\n\n[core]|" \
    /etc/pacman.conf
grep -q '^\[e2e\]' /etc/pacman.conf || fail "could not add the [e2e] repo to pacman.conf"

# publish NAME [SED]: build pkgs/NAME (edited by SED) with plain makepkg, as a
# repo builds it, and add it to the local repo in place of any older version.
publish() {
    local dir pkg
    dir=$(stage_pkg "$1")
    [[ -z ${2:-} ]] || sed -i "$2" "$dir/PKGBUILD"
    # -d: a repo builds against its own packages, not this host's.
    (cd "$dir" && makepkg -fd --noconfirm </dev/null >/dev/null)
    # "$1-<digit>": not the -debug package makepkg also writes. stage_pkg
    # starts from a fresh copy, so there is exactly one.
    local pkgs=("$dir"/"$1"-[0-9]*.pkg.tar.*)
    pkg=${pkgs[0]}
    [[ -f $pkg ]] || fail "makepkg built no $1 package"
    cp "$pkg" "$repo"/
    repo-add -q -R "$repo/e2e.db.tar.gz" "$repo/${pkg##*/}"
    chmod -R a+rX "$repo"
}

step "a repo library, and a program sysforge builds against it"
publish e2e-sflib
sudo pacman -Sy --noconfirm e2e-sflib
app=$(stage_pkg e2e-sfapp)
sysforge build "$app" -si </dev/null
assert_recorded e2e-sfapp
[[ $(e2e-sfapp) == 42 ]] || fail "e2e-sfapp does not run"

step "the repo bumps the library's soname; the program has a new release"
publish e2e-sflib "s/^_so=.*/_so=2/; s/^pkgver=.*/pkgver=2.0/"
sed -i 's/^pkgrel=.*/pkgrel=2/' "$app/PKGBUILD"

step "update --sysupgrade upgrades the library first, then builds against it"
sysforge update --yes --sysupgrade </dev/null
[[ $(pacman -Q e2e-sflib) == "e2e-sflib 2.0-1" ]] || fail "the library was not upgraded"
[[ $(e2e-sfapp) == 42 ]] || fail "e2e-sfapp does not run: built before the library upgrade"
ldd /usr/bin/e2e-sfapp | grep -q 'libsfe2e.so.2' \
    || fail "e2e-sfapp still links libsfe2e.so.1: $(ldd /usr/bin/e2e-sfapp)"
# The container's own packages can be flagged (its image drops optional
# libraries); what matters is that the run's own build is not among them.
! grep -qx e2e-sfapp "$STATE_DIR/sentinels/linkage" 2>/dev/null \
    || fail "the run left e2e-sfapp needing a gone library"
assert_no_sentinel

step "a second bump, with no new release: the dry run forecasts the rebuild (4.1.0-F9)"
publish e2e-sflib "s/^_so=.*/_so=3/; s/^pkgver=.*/pkgver=3.0/"
out=$(sysforge update --dry-run --sysupgrade </dev/null 2>&1) || fail "update --dry-run failed: $out"
grep -qE 'e2e-sfapp .*libsfe2e\.so 2 .* 3' <<<"$out" || fail "the plan does not name the library change: $out"
[[ $(pacman -Q e2e-sflib) == "e2e-sflib 2.0-1" ]] || fail "the dry run upgraded the library"

step "the run rebuilds it against the new library"
sysforge update --yes --sysupgrade </dev/null
[[ $(e2e-sfapp) == 42 ]] || fail "e2e-sfapp does not run after the second bump"
ldd /usr/bin/e2e-sfapp | grep -q 'libsfe2e.so.3' \
    || fail "e2e-sfapp was not rebuilt: $(ldd /usr/bin/e2e-sfapp)"

step "a repo package that needs a newer version of a sysforge build"
publish e2e-sfuser
sudo pacman -Sy --noconfirm e2e-sfuser
publish e2e-sfapp "s/^pkgver=.*/pkgver=3.0/"
publish e2e-sfuser "s/^_needs=.*/_needs=3.0/; s/^pkgver=.*/pkgver=2.0/"
sed -i 's/^pkgver=.*/pkgver=3.0/; s/^pkgrel=.*/pkgrel=1/' "$app/PKGBUILD"

step "the upgrade waits for the run's own build instead of taking the repo's"
# -v: the deferral is a warning, narration shown from -v up.
out=$(sysforge -v update --yes --sysupgrade </dev/null 2>&1) || fail "update failed: $out"
echo "$out"
grep -q 'would replace e2e-sfapp' <<<"$out" || fail "the early upgrade did not name e2e-sfapp"
# pacman.log: e2e-sfapp 3.0 (this run's build) went in before e2e-sfuser 2.
order=$(grep -oE 'upgraded (e2e-sfapp|e2e-sfuser) \([^)]*\)' /var/log/pacman.log | tail -2)
[[ $order == *"e2e-sfapp (1.0-2 -> 3.0-1)"*$'\n'*"e2e-sfuser"* ]] \
    || fail "e2e-sfuser was not upgraded after the run's e2e-sfapp build: $order"
[[ $(pacman -Q e2e-sfuser) == "e2e-sfuser 2.0-1" ]] || fail "the trailing upgrade did not run"
[[ $(pacman -Q e2e-sfapp) == "e2e-sfapp 3.0-1" ]] || fail "e2e-sfapp is not at 3.0"
assert_built_here e2e-sfapp
[[ $(state_get e2e-sfapp build_mode) == source_built ]] \
    || fail "e2e-sfapp is no longer a sysforge build: $(state_get e2e-sfapp build_mode)"
assert_no_sentinel

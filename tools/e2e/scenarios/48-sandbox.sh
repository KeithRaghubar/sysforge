# shellcheck shell=bash
# The build sandbox (3.5.0-DEV29), [security] sandbox_builds = true: an AUR
# package, a package that needs another sysforge build (which the chroot can only
# get from the local repo) and a -git package are built in the clean chroot, and
# build_state.toml says so and names the chroot's compiler. Needs a booted
# system for systemd-nspawn, so run.sh skips it in a container: make vm-e2e.
# Networked: the chroot's base-devel, the AUR.
# start: ready
# needs: systemd

conf=/etc/sysforge/sysforge.toml

# assert_sandboxed PKG DIR: PKG's archive in DIR was built in the chroot, and is
# recorded so. Two sources: .BUILDINFO is makepkg's own record of the directory
# it built in, which is /build only inside the container.
assert_sandboxed() {
    local pkg=$1 archive
    archive=$(find "$2" -maxdepth 1 -name "$pkg-[0-9r]*.pkg.tar*" ! -name '*.sig' -printf '%T@ %p\n' | sort -n | tail -1 | cut -d' ' -f2-)
    [[ -n $archive ]] || fail "no $pkg archive in $2"
    bsdtar -xOqf "$archive" .BUILDINFO | grep -q '^builddir = /build' \
        || fail "$archive was not built in the chroot: $(bsdtar -xOqf "$archive" .BUILDINFO | grep '^builddir')"
    [[ $(state_get "$pkg" sandboxed) == True ]] || fail "$pkg is recorded sandboxed = $(state_get "$pkg" sandboxed)"
    assert_installed "$pkg"
    assert_no_sentinel
}

step "a clean chroot, and the sandbox on"
if [[ ! -d ~/chroot/root ]]; then
    mkdir -p ~/chroot
    mkarchroot ~/chroot/root base-devel >/dev/null
fi
sudo sed -i 's/^sandbox_builds = false$/sandbox_builds = true/' "$conf"
grep -q '^sandbox_builds = true$' "$conf" || fail "could not turn sandbox_builds on"

# How often the chroot base, not a build's copy of it, was updated (4.0.1-F9).
base_updates() { sudo grep -c 'starting full system upgrade' ~/chroot/root/var/log/pacman.log || true; }

step "a package with no unusual dependencies, after the chroot base is updated"
dir=$(stage_pkg e2e-hello)
before=$(base_updates)
sysforge build "$dir" -si </dev/null
assert_sandboxed e2e-hello "$dir"
(( $(base_updates) == before + 1 )) || fail "the chroot base was updated $(( $(base_updates) - before )) times, not once"
# The chroot has the repo gcc, as this system does: recorded as a host build's.
[[ $(state_get e2e-hello toolchain_fingerprint) != sandbox* ]] \
    || fail "the same gcc in the chroot is recorded as another: $(state_get e2e-hello toolchain_fingerprint)"

step "a package that needs it: the chroot installs it from the local repo"
dir=$(stage_pkg e2e-hello-user)
sysforge build "$dir" -si </dev/null
assert_sandboxed e2e-hello-user "$dir"
[[ $(cat /usr/share/e2e-hello-user/greeting) == "$(e2e-hello)" ]] || fail "the build did not run e2e-hello"

step "a -git package, with a host gcc the chroot does not have"
upstream=~/e2e/upstream/sandbox
rm -rf "$upstream"
mkdir -p "$upstream"
cp "$E2E_DIR/pkgs/e2e-hello/hello.c" "$upstream/"
git -C "$upstream" init -q -b main
git -C "$upstream" add hello.c
git -C "$upstream" -c user.name=e2e -c user.email=e2e@localhost commit -q -m one
dir=$(stage_pkg e2e-hello-git)
sed -i "s|@UPSTREAM@|$upstream|" "$dir/PKGBUILD"
# A compiler built here differs from the repo's in size and mtime; a new mtime
# is enough to make it another one.
stamp=$(mktemp)
touch -r /usr/bin/gcc "$stamp"
sudo touch /usr/bin/gcc
sysforge build "$dir" -si </dev/null
sudo touch -r "$stamp" /usr/bin/gcc
assert_sandboxed e2e-hello-git "$dir"
[[ $(pacman -Q e2e-hello-git) == *" r1."* ]] || fail "pkgver() did not run: $(pacman -Q e2e-hello-git)"
[[ $(state_get e2e-hello-git built_upstream_commit) == "$(git -C "$upstream" rev-parse HEAD)" ]] \
    || fail "build_state.toml did not record the commit built"
[[ $(state_get e2e-hello-git toolchain_fingerprint) == 'sandbox|gcc|'* ]] \
    || fail "the chroot's gcc is not recorded: $(state_get e2e-hello-git toolchain_fingerprint)"

step "an AUR package"
shown=$(mktemp)
answer '\[a\]ccept' a -- sysforge build cbonsai -si | tee "$shown"
# This is an SSH session, where polkit wants a password for the sleep inhibitor:
# the build goes on without it, and nothing asks on the terminal (4.0.1-B27).
if grep -q 'AUTHENTICATING FOR' "$shown"; then
    fail "polkit asked for a password during the build"
fi
assert_sandboxed cbonsai ~/src/cbonsai
cbonsai -p >/dev/null

step "--no-sandbox builds on the host again"
dir=$(stage_pkg e2e-hello)
sysforge build "$dir" -si --no-sandbox </dev/null
[[ $(state_get e2e-hello sandboxed) == False ]] || fail "--no-sandbox is recorded sandboxed = $(state_get e2e-hello sandboxed)"

sudo sed -i 's/^sandbox_builds = true$/sandbox_builds = false/' "$conf"
sudo pacman -Rns --noconfirm e2e-hello-user e2e-hello-git e2e-hello >/dev/null

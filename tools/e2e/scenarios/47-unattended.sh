# shellcheck shell=bash
# Unattended runs (3.5.0-F20, F21) are for timers and scripts: with stdin
# closed and no controlling terminal they never wait on a prompt, refuse what
# needs consent instead of assuming it, and say why (3.5.0-DEV33).
# start: ready

# no_tty CMD...: CMD with stdin closed, in a new session (no controlling
# terminal), killed after 10 minutes. 124 means it blocked.
no_tty() {
    timeout 600 setsid -w "$@" <&-
}

# run_no_tty CMD...: no_tty, capturing both streams into $out and the exit
# code into $rc; a blocked run fails the scenario.
run_no_tty() {
    rc=0
    out=$(no_tty "$@" 2>&1) || rc=$?
    echo "$out"
    [[ $rc != 124 ]] || fail "\`$*\` blocked (killed after 10 minutes)"
    # A crash also exits non-zero; a refusal must not be one (4.1.0-B7).
    ! grep -q '^Traceback ' <<<"$out" || fail "\`$*\` crashed"
}

git_e2e() { git -c user.name=e2e -c user.email=e2e@localhost "$@"; }

dir=$(stage_pkg e2e-hello)
(cd "$dir" && git init -q && git_e2e add -A && git_e2e commit -qm init)

# makepkg's own -debug package, installed by another tool from a directory that
# is gone since: sysforge reinstalls it with the build, and must not record it,
# or the update below could read that directory (4.2.0-B15).
helper=$(mktemp -d)
cp "$dir"/PKGBUILD "$dir"/hello.c "$helper"/
(cd "$helper" && makepkg -fsi --noconfirm </dev/null >/dev/null 2>&1)
assert_installed e2e-hello-debug
rm -rf "$helper"

step "a reviewed, installed build"
answer 'a\]ccept' 'a' -- sysforge build "$dir" -si
assert_installed e2e-hello
assert_recorded e2e-hello
[[ $(state_get e2e-hello-debug build_mode) != source_built ]] || fail "the -debug package was recorded as a build"

step "a change that waits for review"
sed -i 's/^pkgrel=.*/pkgrel=2/' "$dir/PKGBUILD"
(cd "$dir" && git_e2e commit -qam bump)
before=$(pacman -Q e2e-hello)

step "update --unattended refuses it without asking, and says so"
run_no_tty sysforge --unattended update --offline
[[ $rc == 1 ]] || fail "update --unattended exited $rc, expected 1 for a refusal"
grep -q 'Refused at review' <<<"$out" || fail "the refusal was not reported"
[[ $(pacman -Q e2e-hello) == "$before" ]] || fail "e2e-hello was rebuilt without a review"
assert_no_sentinel

step "update --yes with no terminal refuses the same change"
run_no_tty sysforge update --yes --offline
[[ $rc == 1 ]] || fail "update --yes exited $rc, expected 1 for a refusal"
[[ $(pacman -Q e2e-hello) == "$before" ]] || fail "e2e-hello was rebuilt without a review"

step "build --unattended refuses a repo package that was never opted in"
# Under `run.sh --here` (CI) 20-repo-optin ran on this system first and left
# tree opted in and installed: take the opt-in out for this step, put the
# file back after, and compare against what was installed before.
pkgs_toml=/etc/sysforge/packages.toml
sudo cp "$pkgs_toml" /tmp/packages.toml.e2e-47
sysforge packages remove tree </dev/null >/dev/null 2>&1 || true
grep -q '^name = "tree"' "$pkgs_toml" && fail "could not take tree's opt-in out"
tree_before=$(pacman -Q tree 2>/dev/null || true)
tree=$(stage_pkg tree)
run_no_tty sysforge --unattended build "$tree" -si
[[ $rc == 1 ]] || fail "build of an un-opted-in repo package exited $rc unattended, expected 1"
grep -q tree <<<"$out" || fail "the refusal did not name tree"
[[ $(pacman -Q tree 2>/dev/null || true) == "$tree_before" ]] \
    || fail "tree changed without an opt-in: ${tree_before:-not installed} -> $(pacman -Q tree)"
grep -q '^name = "tree"' "$pkgs_toml" && fail "an unattended build saved an opt-in"
sudo mv /tmp/packages.toml.e2e-47 "$pkgs_toml"

step "uninstall --yes completes with no terminal"
run_no_tty sysforge --unattended uninstall --yes e2e-hello
[[ $rc == 0 ]] || fail "uninstall --yes exited $rc"
assert_not_installed e2e-hello
assert_no_sentinel

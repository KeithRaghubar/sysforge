# shellcheck shell=bash
# A soname bump under a local build (4.1.0-F6): a library upgrade outside
# sysforge removes the soname a sysforge-built program needs. The
# sysforge-linkage.hook names the program right under the transaction and
# records it, and the next `update` rebuilds it against the new library.
# start: ready

sentinels=$STATE_DIR/sentinels

# install_lib SO: build e2e-sflib with soname version SO and install it with
# plain pacman, the way a repo upgrade arrives.
install_lib() {
    local dir
    dir=$(stage_pkg e2e-sflib)
    sed -i "s/^_so=.*/_so=$1/; s/^pkgver=.*/pkgver=$1.0/" "$dir/PKGBUILD"
    (cd "$dir" && makepkg -f --noconfirm </dev/null)
    sudo pacman -U --noconfirm "$dir"/e2e-sflib-"$1".0-1-*.pkg.tar.* 2>&1
}

step "a library, and a program sysforge builds against it"
install_lib 1 >/dev/null
sysforge build "$(stage_pkg e2e-sfapp)" -si </dev/null
assert_recorded e2e-sfapp
[[ $(e2e-sfapp) == 42 ]] || fail "e2e-sfapp does not run"
[[ ! -e $sentinels/linkage ]] || fail "a linkage sentinel before anything broke"

step "the library's soname bump is reported under the transaction"
out=$(install_lib 2) || fail "the library upgrade failed: $out"
echo "$out"
grep -q 'e2e-sfapp: /usr/bin/e2e-sfapp needs libsfe2e.so.1' <<<"$out" \
    || fail "the linkage hook did not name e2e-sfapp"
grep -q 'sysforge repair' <<<"$out" || fail "the report gave no rebuild command"
grep -qx e2e-sfapp "$sentinels/linkage" || fail "the linkage hook left no sentinel naming e2e-sfapp"

step "doctor agrees"
out=$(sysforge doctor pkg e2e-sfapp </dev/null 2>&1) && fail "doctor pkg passed a broken e2e-sfapp"
echo "$out"
grep -q "NEEDED lib 'libsfe2e.so.1'" <<<"$out" || fail "doctor did not report the missing library"

step "update --dry-run lists the rebuild and keeps the sentinel"
out=$(sysforge update --dry-run --no-sysupgrade </dev/null 2>&1) || fail "update --dry-run failed: $out"
echo "$out"
grep -q 'library or symbol that is gone' <<<"$out" || fail "the plan did not list e2e-sfapp's rebuild"
grep -qE 'rebuild +e2e-sfapp +~[0-9]+s ' <<<"$out" || fail "the plan gave e2e-sfapp no build time (4.2.0-F8)"
grep -q 'Estimated build time: ~' <<<"$out" || fail "the plan gave no total build time"
[[ -e $sentinels/linkage ]] || fail "update --dry-run consumed the linkage sentinel"

step "update rebuilds it"
sysforge update --yes --no-sysupgrade </dev/null
[[ $(e2e-sfapp) == 42 ]] || fail "e2e-sfapp still does not run"
[[ ! -e $sentinels/linkage ]] || fail "the linkage sentinel survived the rebuild"
assert_no_sentinel


step "the command the hook prints repairs it too, and it stays sysforge's"
# The version hasn't changed and the earlier package file is still there, so a
# plain `build` would reuse it (4.2.0-B3).
out=$(install_lib 3) || fail "the library upgrade failed: $out"
if e2e-sfapp; then fail "e2e-sfapp still runs without libsfe2e.so.2"; fi
cmd=$(sed -n 's/^.*repair before you reboot: //p' <<<"$out")
[[ $cmd == "sysforge repair" ]] || fail "unexpected repair command: $cmd"
$cmd --yes </dev/null
[[ $(e2e-sfapp) == 42 ]] || fail "\`$cmd\` did not repair e2e-sfapp"
[[ $(state_get e2e-sfapp build_mode) == source_built ]] || fail "the repair dropped e2e-sfapp's record"
[[ ! -e $sentinels/linkage && ! -e $STATE_DIR/repair-queue.toml ]] || fail "a repaired package stayed queued"

step "doctor queues what it finds, and update rebuilds it"
install_lib 4 >/dev/null
sudo rm "$sentinels/linkage"  # as if the hook were not installed
expect_exit 1 sysforge doctor pkg e2e-sfapp --no-queue </dev/null
expect_exit 1 sysforge doctor pkg e2e-sfapp --json </dev/null >/dev/null
[[ ! -e $STATE_DIR/repair-queue.toml ]] || fail "--no-queue or --json queued a package"
expect_exit 1 sysforge doctor pkg e2e-sfapp </dev/null
grep -q e2e-sfapp "$STATE_DIR/repair-queue.toml" || fail "doctor did not queue e2e-sfapp"
sysforge update --yes --no-sysupgrade </dev/null
[[ $(e2e-sfapp) == 42 ]] || fail "update did not rebuild what doctor queued"
[[ ! -e $STATE_DIR/repair-queue.toml ]] || fail "the repaired package stayed queued"

step "doctor --apply repairs on its own"
install_lib 5 >/dev/null
sysforge doctor pkg e2e-sfapp --shallow --apply --yes </dev/null
[[ $(e2e-sfapp) == 42 ]] || fail "doctor --apply did not repair e2e-sfapp"

step "a symbol dropped under the same soname takes the deep scan to find"
lib=$(stage_pkg e2e-sflib)
sed -i 's/^_so=.*/_so=5/; s/^pkgver=.*/pkgver=5.1/' "$lib/PKGBUILD"
sed -i 's/sfe2e_answer/sfe2e_renamed/' "$lib/lib.c"
(cd "$lib" && makepkg -f --noconfirm </dev/null)
sudo pacman -U --noconfirm "$lib"/e2e-sflib-5.1-1-*.pkg.tar.* >/dev/null
if e2e-sfapp; then fail "e2e-sfapp still runs without sfe2e_answer"; fi
sysforge doctor pkg e2e-sfapp --abi --shallow --no-queue </dev/null
out=$(sysforge doctor pkg e2e-sfapp --abi --shallow --no-queue --deep </dev/null 2>&1) \
    && fail "the deep scan passed e2e-sfapp"
echo "$out"
grep -q 'provides the symbol sfe2e_answer' <<<"$out" || fail "the deep scan did not name the symbol"
install_lib 5 >/dev/null

step "build says when it compiles nothing"
output_has 'nothing compiled' sysforge build ~/e2e/e2e-sfapp </dev/null \
    || fail "build reused the earlier package file without saying so"
assert_no_sentinel

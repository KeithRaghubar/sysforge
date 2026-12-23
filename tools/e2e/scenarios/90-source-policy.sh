# shellcheck shell=bash
# sysforge.toml keys that stop code coming in: with the AUR turned off a
# package only the AUR has is refused before any lookup (a PKGBUILD directory
# of your own still builds), and with sources
# frozen an AUR package is refused before it is cloned. Both runs exit
# non-zero and leave nothing behind.
# start: ready

conf=/etc/sysforge/sysforge.toml

step "with the AUR off, an AUR-only name is refused without a lookup"
sudo sed -i 's/^#enabled = true$/enabled = false/' "$conf"
grep -q '^enabled = false$' "$conf" || fail "could not turn the AUR off"
out=$(sysforge build e2e-not-in-any-repo </dev/null 2>&1) && fail "the build succeeded: $out"
grep -q 'enabled = false' <<<"$out" || fail "the refusal did not name [aur] enabled: $out"
[[ ! -e ~/src/e2e-not-in-any-repo ]] || fail "a checkout was created"
output_has tree sysforge search tree </dev/null \
    || fail "search found no repo package with the AUR off"

step "with the AUR off, a PKGBUILD directory of your own still builds"
# 4.1.0-B9: `build <dir>` labels it "aur", and with no .git it was refused as
# an AUR checkout although there is nothing to clone or fetch.
hello=$(stage_pkg e2e-hello)
sysforge build "$hello" -si </dev/null || fail "the build of a local PKGBUILD directory failed"
assert_installed e2e-hello
assert_recorded e2e-hello
sudo sed -i 's/^enabled = false$/#enabled = true/' "$conf"

step "with sources frozen, an AUR package is not cloned"
sudo sed -i 's/^freeze_sources = false$/freeze_sources = true/' "$conf"
grep -q '^freeze_sources = true$' "$conf" || fail "could not freeze sources"
rm -rf ~/src/cbonsai
expect_exit 1 sysforge build cbonsai </dev/null
[[ ! -e ~/src/cbonsai ]] || fail "a frozen run cloned cbonsai"

step "--no-frozen lifts the configured freeze for one run"
sysforge --no-frozen fetch cbonsai </dev/null
[[ -f ~/src/cbonsai/PKGBUILD ]] || fail "--no-frozen did not let the clone through"
rm -rf ~/src/cbonsai
expect_exit 1 sysforge fetch cbonsai </dev/null
[[ ! -e ~/src/cbonsai ]] || fail "the freeze did not come back after --no-frozen"
sudo sed -i 's/^freeze_sources = true$/freeze_sources = false/' "$conf"

step "--frozen refuses a clone with the freeze off in the config"
expect_exit 1 sysforge --frozen fetch cbonsai </dev/null
[[ ! -e ~/src/cbonsai ]] || fail "--frozen let cbonsai be cloned"

step "--thaw lets the named package through, and only that one"
expect_exit 1 sysforge --frozen --thaw e2e-hello fetch cbonsai </dev/null
[[ ! -e ~/src/cbonsai ]] || fail "thawing another package let cbonsai be cloned"
sysforge --frozen --thaw cbonsai fetch cbonsai </dev/null
[[ -f ~/src/cbonsai/PKGBUILD ]] || fail "--thaw cbonsai did not let the clone through"
assert_no_sentinel

# shellcheck shell=bash
# Package PGO as docs/guides/pgo.md has it (3.5.0-DEV32): `build --pgo=record`,
# a run of the program, `build --pgo=use`, then a plain rebuild. Asserts on what
# was collected, recorded and reused, never on speed.
# start: ready

profiles=/etc/sysforge/profiles.toml
store=/var/cache/sysforge/pgo/e2e-pgo
profdata=$store/e2e-pgo.profdata
rounds=100000

step "the LLVM toolchain, as the guide asks"
sudo pacman -Syu --noconfirm --needed clang lld llvm compiler-rt >/dev/null
# Put back at the end: under --here the scenarios share one system.
sudo cp "$profiles" "$profiles.e2e"
sudo sed -i -e '/^\[defaults\]/,/^\[/{/^toolchain *=/d}' \
    -e '/^\[defaults\]/a toolchain = "llvm"' "$profiles"
dir=$(stage_pkg e2e-pgo)

step "record: an instrumented build under the package's own name"
sysforge build "$dir" --pgo=record -si </dev/null
assert_installed e2e-pgo
assert_no_sentinel

step "training: the installed program writes its counts to the store"
e2e-pgo "$rounds"
compgen -G "$store/*.profraw" >/dev/null || fail "no .profraw in $store after running e2e-pgo"
output_has "pgo/e2e-pgo" sysforge state profiles </dev/null \
    || fail "state profiles does not list pgo/e2e-pgo"

step "use: the counts are merged and the rebuild takes them"
sysforge build "$dir" --pgo=use -si </dev/null
assert_installed e2e-pgo-sysforge
assert_not_installed e2e-pgo
[[ -f $profdata ]] || fail "no $profdata"
if compgen -G "$store/*.profraw" >/dev/null; then
    fail "merged .profraw files are still in $store"
fi
output_has "\[$rounds\]" llvm-profdata show --counts --function=hot_path "$profdata" \
    || fail "$profdata does not hold hot_path's $rounds calls"
[[ $(state_get e2e-pgo-sysforge build_mode) == pgo ]] \
    || fail "e2e-pgo-sysforge is not recorded as a PGO build"
[[ $(state_get e2e-pgo-sysforge build_inputs) == *"pgo_profile=$profdata"* ]] \
    || fail "the build did not record the profile it used"
e2e-pgo 1
assert_no_sentinel

step "a plain rebuild keeps the profile"
before=$(state_get e2e-pgo-sysforge built_at)
sysforge build "$dir" -sif </dev/null
assert_installed e2e-pgo-sysforge
[[ $(state_get e2e-pgo-sysforge built_at) != "$before" ]] || fail "the plain build rebuilt nothing"
[[ $(state_get e2e-pgo-sysforge build_inputs) == *"pgo_profile=$profdata"* ]] \
    || fail "the plain rebuild dropped the profile"

step "clean up"
sysforge state profiles --delete pgo/e2e-pgo --yes </dev/null
[[ ! -e $profdata ]] || fail "state profiles --delete left $profdata"
sysforge uninstall e2e-pgo-sysforge --yes </dev/null
assert_not_installed e2e-pgo-sysforge
sudo mv "$profiles.e2e" "$profiles"
assert_no_sentinel

# shellcheck shell=bash
# The BOLT sequence (4.0.1-DEV2): `run toolchain` with [bolt] on, then
# --bolt-only, then a plain run, then [bolt] off. Each run meets what the one
# before it left, down to `pgo = false` putting stock back (4.0.1-F7): the BOLTed tree and its kept original, the repackaged archives,
# the reuse records and build_state. llvm is a stand-in (pkgs/llvm) that runs
# the repos' llvm-bolt on a small library; a seeded profile skips Passes 1 to 3.
# start: ready

tc=/etc/sysforge/toolchain.toml
store=/var/cache/sysforge/llvm-pgo
cache=/var/cache/sysforge/build-cache/build_cache.json
suite=(llvm clang clang-libs)
lib=libclang-cpp.so.0.1

step "the stock LLVM, and a stand-in llvm at its version"
sudo pacman -Syu --noconfirm --needed llvm clang lld llvm-bolt cmake ninja >/dev/null
version=$(pacman -Q llvm | cut -d' ' -f2)
[[ $version != *:* ]] || fail "llvm has an epoch now ($version): pkgs/llvm needs one too"
src=$(stage_pkg llvm)
mkdir -p ~/src
rm -rf ~/src/llvm
mv "$src" ~/src/llvm
sed -i "s/@PKGVER@/${version%-*}/; s/@PKGREL@/${version##*-}/" ~/src/llvm/PKGBUILD

# Its own toolchain.toml, not edits to the shipped one: under --here the
# scenarios before this one have changed it. Put back at the end, with
# profiles.toml, whose default toolchain the stage sets.
sudo cp "$tc" "$tc.e2e"
sudo cp /etc/sysforge/profiles.toml /etc/sysforge/profiles.toml.e2e
# write_config BOLT [PGO]: toolchain.toml with [bolt] enabled = BOLT, pgo = PGO.
write_config() {
    sudo tee "$tc" >/dev/null <<TOML
enabled = true
compiler = "llvm"
pgo = ${2:-true}
reuse_unchanged = true
min_build_free_gb = 1

[bolt]
enabled = $1

[packages]
pgo = ["llvm", "clang", "clang-libs"]
non_pgo = []
lib32 = []
TOML
}
write_config true

# Any file does as the profile: the stand-in's CMake never reads it.
echo "end-to-end profile" | sudo tee "$store/clang.profdata" >/dev/null
echo "${version%%.*}" | sudo tee "$store/clang.profdata.version" >/dev/null

log=~/e2e/toolchain.log
# toolchain [FLAG]...: `run toolchain` at a terminal, its prompts answered yes,
# the output kept in $log, without its colours: they would split what the
# checks below look for.
toolchain() {
    answer 'Proceed with .*\[y/N\]' 'y\n' 'Reuse existing profdata' 'y\n' -- \
        sysforge run toolchain --no-update "$@" | tee "$log"
    sed -i 's/\x1b\[[0-9;]*m//g' "$log"
    assert_no_sentinel
}
logged() {
    grep -q -- "$1" "$log" || fail "the run did not print: $1"
}
not_logged() {
    if grep -q -- "$1" "$log"; then
        fail "the run printed: $1"
    fi
}

tree_lib() {
    echo ~/builds/llvm/src/llvm-project-*/build/lib
}
# has_section FILE SECTION: the ELF file has SECTION.
has_section() {
    [[ $(readelf -SW "$1") == *" $2 "* ]]
}
assert_bolted() {
    has_section "$1" .note.bolt_info || fail "$1 is not BOLT output"
}
assert_not_bolted() {
    if has_section "$1" .note.bolt_info; then
        fail "$1 is BOLT output"
    fi
}
# The change summary, the last thing a run prints, names each package of the
# suite. From its heading on: the tables before the build name them too.
assert_summary_lists_suite() {
    local pkg summary
    summary=$(sed -n '/\[SYSFORGE\] Toolchain stage/,$p' "$log")
    for pkg in "${suite[@]}"; do
        grep -q "^    $pkg  " <<<"$summary" || fail "the change summary does not list $pkg: $summary"
    done
}
# The reuse record of the PGO build describes the archives on disk, so the next
# run can find them unchanged (4.0.1-B12).
assert_record_matches_archives() {
    python3 - "$cache" <<'PY' || fail "the reuse record does not match the archives on disk"
import json, os, sys
with open(sys.argv[1]) as f:
    artifacts = json.load(f)["build-pgo\0llvm"]["artifacts"]
assert len(artifacts) == 3, artifacts
for a in artifacts:
    st = os.stat(a["artifact"])
    assert (st.st_size, st.st_mtime_ns) == (a["size"], a["mtime"]), a
PY
}
# The tree's objects, with their mtimes: the same before and after a run that
# compiled nothing.
objects() {
    find "$(tree_lib)/.." -name '*.o' -printf '%p %T@\n' | sort
}

step "a full run BOLTs the tree it built, and installs the result"
toolchain
logged "$lib rewritten (clang-libs recorded bolt_llvm)"
assert_summary_lists_suite
assert_bolted "$(tree_lib)/$lib"
kept=$(tree_lib)/.sysforge-prebolt/$lib
assert_not_bolted "$kept"
has_section "$kept" .rela.text || fail "the kept original has no relocations"
assert_bolted "/usr/lib/sysforge-e2e/$lib"
[[ $(state_get clang-libs build_mode) == bolt_llvm ]] || fail "clang-libs is recorded $(state_get clang-libs build_mode)"
[[ $(state_get clang build_mode) != bolt_llvm ]] || fail "clang, which has no BOLTed library, is recorded bolt_llvm"
assert_record_matches_archives

step "--bolt-only starts from the kept original and compiles nothing"
before=$(objects)
toolchain --bolt-only
logged "last Pass-4a build tree, nothing rebuilt"
logged "$lib rewritten (clang-libs recorded bolt_llvm)"
[[ $(objects) == "$before" ]] || fail "--bolt-only recompiled the tree"
assert_bolted "/usr/lib/sysforge-e2e/$lib"
assert_record_matches_archives
assert_summary_lists_suite

step "a plain run reuses the build and does not BOLT it twice"
toolchain
logged "reusing cached build of llvm"
logged "already applied (clang-libs, reused from the last run)"
not_logged "Making package"
assert_bolted "/usr/lib/sysforge-e2e/$lib"

step "with BOLT off the next run rebuilds without it"
write_config false
toolchain
not_logged "reusing cached build of llvm"
logged "Making package: llvm"
not_logged "BOLT"
assert_not_bolted "/usr/lib/sysforge-e2e/$lib"
[[ $(state_get clang-libs build_mode) != bolt_llvm ]] || fail "clang-libs is still recorded bolt_llvm"

step "pgo = false puts the stock LLVM back, at the same version"
[[ -e /usr/lib/sysforge-e2e/$lib ]] || fail "the stand-in is not installed"
write_config false false
toolchain
logged "replacing sysforge's builds of: clang clang-libs llvm"
not_logged "DEPRECATED"
[[ ! -e /usr/lib/sysforge-e2e/$lib ]] || fail "the stand-in is still installed"
[[ $(pacman -Q llvm) == "llvm $version" ]] || fail "llvm is at $(pacman -Q llvm), not $version"
for pkg in "${suite[@]}"; do
    [[ -z $(state_get "$pkg" build_mode) ]] || fail "$pkg is still recorded as a sysforge build"
done
sudo mv "$tc.e2e" "$tc"
sudo mv /etc/sysforge/profiles.toml.e2e /etc/sysforge/profiles.toml
rm -rf ~/src/llvm ~/builds/llvm

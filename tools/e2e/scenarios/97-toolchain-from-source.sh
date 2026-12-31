# shellcheck shell=bash
# `run toolchain` across the upgrade that removed the PGO and BOLT build
# (4.0.1-F8), then from source and back. The config, records and profile a 4.x
# run left must not stop any command, and must lead back to the stock LLVM.
# llvm is a stand-in (pkgs/llvm) that builds one small library.
# start: ready

tc=/etc/sysforge/toolchain.toml
packages=/etc/sysforge/packages.toml
profiles=/etc/sysforge/profiles.toml
store=/var/cache/sysforge/llvm-pgo
suite=(llvm clang clang-libs)
built=/usr/lib/sysforge-e2e/libe2e-llvm.so

step "the stock LLVM, and a stand-in llvm at its version"
sudo pacman -Syu --noconfirm --needed llvm clang lld cmake ninja >/dev/null
version=$(pacman -Q llvm | cut -d' ' -f2)
[[ $version != *:* ]] || fail "llvm has an epoch now ($version): pkgs/llvm needs one too"
src=$(stage_pkg llvm)
mkdir -p ~/src
rm -rf ~/src/llvm
mv "$src" ~/src/llvm
sed -i "s/@PKGVER@/${version%-*}/; s/@PKGREL@/${version##*-}/" ~/src/llvm/PKGBUILD

# Put back at the end: under --here the scenarios after this one read them.
for f in "$tc" "$packages" "$profiles"; do sudo cp "$f" "$f.e2e"; done

log=~/e2e/toolchain.log
# toolchain: `run toolchain` at a terminal, its prompts answered yes, the
# output kept in $log.
toolchain() {
    answer 'Proceed with .*\[y/N\]' 'y\n' -- sysforge run toolchain --no-update | tee "$log"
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
repo_mode() {
    printf '[build]\nrepo_mode = "%s"\n' "$1" | sudo tee "$packages" >/dev/null
}
assert_stock() {
    local pkg
    for pkg in "${suite[@]}"; do
        [[ -z $(state_get "$pkg" build_mode) ]] || fail "$pkg is still recorded as a sysforge build"
    done
    [[ $(pacman -Q llvm) == "llvm $version" ]] || fail "llvm is at $(pacman -Q llvm), not $version"
}

step "what a 4.x PGO and BOLT build left: settings, records and a profile"
sudo tee "$tc" >/dev/null <<'TOML'
enabled = true
compiler = "llvm"
pgo = true
reuse_unchanged = true
reuse_dep_match = "loose"
pgo_staging1 = "/var/tmp/sysforge-llvm-stage1"
pgo_staging3 = "/var/tmp/sysforge-llvm-stage3"
min_build_free_gb = 1

[bolt]
enabled = true

[packages]
pgo = ["llvm", "clang", "clang-libs"]
non_pgo = []
lib32 = []
training_corpus = ["llvm"]
TOML
sudo tee -a "$profiles" >/dev/null <<'TOML'

[profiles.e2e_old_llvm]
build_mode = "pgo_llvm_toolchain"
TOML
repo_mode pacman
for pkg in "${suite[@]}"; do
    mode=source_built
    [[ $pkg != clang-libs ]] || mode=bolt_llvm
    sudo tee -a "$STATE_DIR/build_state.toml" >/dev/null <<TOML

[$pkg]
pkgbase = "llvm"
pkgver = "${version%-*}"
pkgrel = "${version##*-}"
build_mode = "$mode"
toolchain_variant = "pgo_llvm"
owner_stage = "toolchain"
TOML
done
# Owned by this user: its session has no sysforge group until the next login.
sudo install -d -m 2775 -o "$(id -un)" -g sysforge "$store"
echo "end-to-end profile" | sudo tee "$store/clang.profdata" >/dev/null

step "doctor names the old build, and the way back"
{ sysforge doctor system --toolchain 2>&1 || true; } | tee "$log"
logged "clang, clang-libs, llvm: built by the PGO toolchain build"
logged "sysforge run toolchain"

step "state profiles names the old store, and deletes it"
sysforge state profiles | tee "$log"
logged "Left by the PGO toolchain build"
sysforge state profiles --delete instr-pgo --yes </dev/null
[[ ! -e $store/clang.profdata ]] || fail "the old profile is still there"

step "the old package lists stop the run, naming the fix"
if sysforge run toolchain --no-update </dev/null >"$log" 2>&1; then
    fail "the run went ahead with the old package lists"
fi
logged "sysforge config clean"
assert_no_sentinel

step "with one list, the other old settings install the stock LLVM and say why"
sudo cp "$tc" "$tc.old"
sudo sed -i 's/^pgo = \[/suite = [/; /^non_pgo/d' "$tc"
toolchain
logged "which do nothing since 5.0.0"
logged "replacing sysforge's builds of: clang clang-libs llvm"
not_logged "Making package"
assert_stock

step "config clean merges the lists, drops the old settings and names the plain build mode"
sudo mv "$tc.old" "$tc"
sysforge config clean --yes </dev/null
for key in pgo non_pgo reuse_unchanged reuse_dep_match pgo_staging training_corpus '\[bolt\]'; do
    ! grep -q "^$key" "$tc" || fail "config clean left $key"
done
grep -qx 'suite = \["llvm", "clang", "clang-libs"\]' "$tc" || fail "config clean lost the package list"
grep -A1 '^\[profiles.e2e_old_llvm\]' "$profiles" | grep -q 'build_mode = "source_built"' \
    || fail "config clean did not rewrite the old build mode"

step "repo_mode = build_from_source builds the suite once and installs it"
repo_mode build_from_source
toolchain
not_logged "do nothing since"
[[ $(grep -c "Making package: llvm" "$log") == 1 ]] || fail "llvm was not built exactly once"
[[ -e $built ]] || fail "the build is not installed"
for pkg in "${suite[@]}"; do
    [[ $(state_get "$pkg" build_mode) == source_built ]] || fail "$pkg is recorded $(state_get "$pkg" build_mode)"
    [[ $(state_get "$pkg" toolchain_variant) == stock_llvm ]] || fail "$pkg names $(state_get "$pkg" toolchain_variant)"
    [[ $(state_get "$pkg" owner_stage) == toolchain ]] || fail "$pkg is not the stage's"
done
clang --version >/dev/null || fail "clang does not run"

step "repo_mode = pacman puts the stock LLVM back, at the same version"
repo_mode pacman
toolchain
logged "replacing sysforge's builds of: clang clang-libs llvm"
[[ ! -e $built ]] || fail "the stand-in is still installed"
assert_stock

for f in "$tc" "$packages" "$profiles"; do sudo mv "$f.e2e" "$f"; done
rm -rf ~/src/llvm ~/builds/llvm

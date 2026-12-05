# shellcheck shell=bash
# A drop-in replacement is installed with pacman's conflict question answered
# yes (--ask=4), and pacman gives that one answer to every conflict question
# in the transaction. So the answer is given only when every conflict the
# install raises is with a package a built one declares it replaces: a drop-in
# beside an unrelated conflict stops, as that conflict alone would, rather
# than removing the unrelated package unasked (4.0.0-B5).
# start: ready

hello=$(stage_pkg e2e-hello)
alt=$(stage_pkg e2e-hello-alt)
dropin=$(stage_pkg e2e-hello-dropin)

step "e2e-hello and e2e-hello-alt installed side by side"
# makepkg alone, so neither has a record that a later build would drift.
sed -i 's/^conflicts=.*/conflicts=()/' "$alt/PKGBUILD"
(cd "$hello" && makepkg -si --noconfirm)
(cd "$alt" && makepkg -si --noconfirm)
assert_installed e2e-hello
assert_installed e2e-hello-alt

step "a drop-in for e2e-hello that also conflicts with e2e-hello-alt: the install stops"
expect_exit 1 sysforge build "$dropin" -si </dev/null
assert_installed e2e-hello
assert_installed e2e-hello-alt
assert_not_installed e2e-hello-dropin
assert_no_sentinel

step "the drop-in alone replaces e2e-hello without a question"
sed -i "s/^conflicts=.*/conflicts=('e2e-hello')/" "$dropin/PKGBUILD"
sysforge build "$dropin" -si --rebuild </dev/null
assert_installed e2e-hello-dropin
assert_built_here e2e-hello-dropin
assert_not_installed e2e-hello
assert_installed e2e-hello-alt
assert_no_sentinel

step "back to e2e-hello alone, as 45-interactive left it for the scenarios sharing this system"
answer 'remove these packages' 'y\n' -- sysforge uninstall e2e-hello-dropin
assert_not_installed e2e-hello-dropin
sudo pacman -R --noconfirm e2e-hello-alt
sysforge build "$hello" -si --rebuild </dev/null
assert_installed e2e-hello
